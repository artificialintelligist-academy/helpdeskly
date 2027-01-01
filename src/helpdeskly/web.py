"""The shop's chat page: the same agent, answering customers in their browser."""

import asyncio
import hashlib
import logging
import secrets
import threading
import time
import uuid
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
)
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import anthropic
import psycopg
from anthropic.lib.credentials import WorkloadIdentityError
from claude_agent_sdk import ClaudeSDKError
from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from opentelemetry.trace import StatusCode, Tracer
from pydantic import BaseModel, Field

from helpdeskly import storage
from helpdeskly.agent import (
    AgentError,
    AgentStopped,
    Conversation,
    explain_agent_error,
    explain_unfinished_reply,
    reply_with_sources,
)
from helpdeskly.client import explain_api_error
from helpdeskly.conversations import (
    CONVERSATION_ENDS_AFTER_MINUTES,
    KEEP_CONVERSATIONS_DAYS,
    ConversationStore,
    conversation_exists,
    forget_old_conversations,
    messages_in_last_hour,
    page_of,
    web_conversation,
)
from helpdeskly.measures import Stopwatch, save_measures
from helpdeskly.metrics import Metrics, open_metrics
from helpdeskly.news import LINE, LOOK_EVERY_SECONDS, News
from helpdeskly.payments import Payments
from helpdeskly.pricing import Bill, metered
from helpdeskly.reply_events import (
    Event,
    add_events,
    ask_to_confirm,
    decide,
    end_question,
    is_decided,
    progress_of,
)
from helpdeskly.storage import Database, Lock
from helpdeskly.ticket_writer import (
    TicketNotFiled,
    Turn,
    questions_and_replies,
    write_ticket,
)
from helpdeskly.tickets import Ticket
from helpdeskly.tools import AddressChange
from helpdeskly.tracing import open_tracer
from helpdeskly.unanswered import (
    HOLD_SECONDS,
    StillAnswering,
    UnansweredMessage,
    add_message,
    count_waiting,
    give_up,
    keep,
    let_go,
    save_reply,
    still_ours,
    take_message,
    unanswered_message,
)

PAGE = Path(__file__).parent / "page"
COOKIE = "helpdeskly_conversation"
MAX_MESSAGE_CHARACTERS = 4000
# Each reply runs a Claude Code of its own, which takes memory and a thread or
# more per processor, and calls the API. So each copy of the page writes this many
# at once, which fits in the limits of the sandbox (compose.yaml), and the other
# messages wait in line.
MAX_REPLIES = 15
# Past this many in the line, the wait would take minutes: better say so.
MAX_WAITING = 200
# When the page turns customers away, they are asked to come back after this.
RETRY_AFTER_SECONDS = 120
# A customer in a line can wait for the API to have room again, so its requests
# are sent again more times than in the terminal: for about half a minute.
API_RETRIES = 6
# Nobody asks a shop this much, but a program could, and each message costs money.
MAX_MESSAGES_PER_HOUR = 20
# A customer who does not answer keeps the order as it was. The reply that waits
# for them keeps its place, so it cannot be for long.
CONFIRM_SECONDS = 120
# When the database is away, a message waits this long before it is tried again.
TRY_AGAIN_SECONDS = 5
# Claude writes many short pieces a second. They are saved together this often,
# which the customer does not notice.
SAVE_EVENTS_EVERY_SECONDS = 0.1
# When a customer loses the connection, their browser connects again after this,
# usually to another copy.
RECONNECT_MILLISECONDS = 500
# Well before the time of a message is up, so one try can fail.
KEEP_EVERY_SECONDS = HOLD_SECONDS / 3
# A try can take TIMEOUT_SECONDS to fail, so the next one comes soon.
KEEP_AGAIN_SECONDS = 1
# When the page stops, the replies being written have this long to end. The other
# messages are for another copy, or for the next start.
FINISH_SECONDS = 5
# The page can run for months, so it files tickets and looks for old
# conversations all along.
TIDY_EVERY_SECONDS = 60 * 60
SECURITY_HEADERS = {
    # The browser runs and loads only the files of this page, so a text that
    # got into it by mistake could not run or send anything.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

STILL_ANSWERING = "Claude is still answering the last message."
THE_END = ServerSentEvent(event="end", data={})
# The highest id that the database can give.
LAST_ID = 2**63 - 1

logger = logging.getLogger(__name__)


class CustomerMessage(BaseModel):
    """What the customer writes in the page, which cannot be only blanks.

    PostgreSQL keeps no text with the character NUL, which nobody writes.
    """

    text: Annotated[
        str,
        Field(
            max_length=MAX_MESSAGE_CHARACTERS,
            pattern=r"^[^\x00]*[^\s\x00][^\x00]*$",
        ),
    ]


class Decision(BaseModel):
    """What the customer decided about the change with this id."""

    id: str
    confirmed: bool


def ready_threads(number: int, name: str) -> ThreadPoolExecutor:
    """Threads of their own for some work, which have already started.

    If one could not start later, a message could be taken with nobody to
    answer it.
    """
    threads = ThreadPoolExecutor(number, thread_name_prefix=name)
    all_of_them = threading.Barrier(number, timeout=TRY_AGAIN_SECONDS)
    for _ in range(number):
        threads.submit(all_of_them.wait)
    return threads


async def run_in[**P, T](
    threads: ThreadPoolExecutor, work: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Do some work in these threads, and wait for it without stopping the page."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(threads, partial(work, *args, **kwargs))


class RunningReply:
    """A reply that this copy of the page writes.

    What the customer may see of it goes to the database, because their next
    request can reach any copy: the one that shows the reply, or the one that
    gets their decision about a change. It also times the reply, since the
    customer sent the message.
    """

    def __init__(
        self,
        db: Database,
        news: News,
        threads: ThreadPoolExecutor,
        message: UnansweredMessage,
    ) -> None:
        self.stopwatch = Stopwatch(message.waited)
        self._db = db
        self._news = news
        self._threads = threads
        self._message = message
        self._unsaved: list[Event] = []

    def _add(self, name: str, data: dict[str, Any] | None = None) -> None:
        self._unsaved.append(Event(name, data or {}))

    async def save_events(self) -> None:
        """Save what happens in the reply, every SAVE_EVENTS_EVERY_SECONDS.

        While the database is away, the customer sees nothing new. The whole
        reply is saved apart, when it ends.
        """
        while True:
            await asyncio.sleep(SAVE_EVENTS_EVERY_SECONDS)
            if not self._unsaved:
                continue
            events, self._unsaved = self._unsaved, []
            try:
                await run_in(self._threads, add_events, self._db, self._message, events)
            except psycopg.Error as error:
                # Any error, because without this task a question to the customer
                # would never be shown, and they could not confirm it.
                logger.error("The customer does not see the reply yet. %s", error)
                self._unsaved = events + self._unsaved
                await asyncio.sleep(LOOK_EVERY_SECONDS)

    def watch(self, event: dict[str, Any]) -> None:
        """Pass on what the customer may see of the API's stream.

        That is the text, and that a tool runs, but not what the tool gets.
        Each response starts from nothing: what Claude writes before it uses
        a tool is not the reply.
        """
        self.stopwatch.watch(event)
        kind = event["type"]
        if kind == "message_start":
            self._add("start")
        elif kind == "content_block_start":
            if event["content_block"]["type"] == "tool_use":
                self._add("tool")
        elif kind == "content_block_delta" and event["delta"]["type"] == "text_delta":
            self._add("text", {"text": event["delta"]["text"]})

    async def confirm(self, change: AddressChange) -> bool:
        """Show the customer a change to their order and wait for their buttons."""
        change_id = str(uuid.uuid4())
        if not await run_in(
            self._threads, ask_to_confirm, self._db, self._message, change_id
        ):
            return False
        self._add("confirm", {"id": change_id, **asdict(change)})
        asked = time.perf_counter()
        try:
            async with asyncio.timeout(CONFIRM_SECONDS):
                await self._wait_for_decision(change_id)
        except TimeoutError:
            pass
        finally:
            self.stopwatch.leave_out(time.perf_counter() - asked)
        confirmed = await self._end_question(change_id)
        self._add("decided", {"id": change_id})
        return confirmed

    async def _wait_for_decision(self, change_id: str) -> None:
        """Wait for the customer, also when the database is away for a while."""
        with self._news.about(self._message.id) as bell:
            while True:
                bell.stop()
                try:
                    if await run_in(self._threads, is_decided, self._db, change_id):
                        return
                except psycopg.OperationalError as error:
                    logger.error("The customer's decision cannot be read. %s", error)
                await bell.wait()

    async def _end_question(self, change_id: str) -> bool:
        """Read what the customer decided, also when the database is away for a while.

        They may have said yes, and then the change has to be made.
        """
        while True:
            try:
                return await run_in(self._threads, end_question, self._db, change_id)
            except psycopg.OperationalError as error:
                logger.error("The customer's decision cannot be read. %s", error)
                await asyncio.sleep(LOOK_EVERY_SECONDS)


class Chats:
    """The conversations of the page: what was said and the replies being written.

    Claude Code runs only while it answers. Each message starts it, goes on
    with the conversation from the database and stops it, so a customer who
    is thinking, or who left, takes no memory. A reply does not depend on
    the page that asked for it: if the customer closes it, Claude finishes,
    and the reply is there when they come back.

    Nor does it depend on this server, because there can be several copies of
    it, and each request of a customer can reach any of them. The messages
    wait in the database, in one line for all of them, and each copy takes the
    oldest one when it has a place: it writes MAX_REPLIES at once. While it
    writes, it keeps saying that it has the message, and saves what the
    customer sees of the reply, so that any copy can show it. When it stops, or
    says nothing for HOLD_SECONDS, another copy takes the message and answers
    it from the start. Each customer in the line sees how many messages are
    before theirs.

    Each reply leaves a trace, which says where its time went: how long it
    waited in line and, from Claude Code, each request to Claude, each tool
    and how long the customer took to confirm a change. The metrics count the
    replies that customers got and the ones they did not. What each reply cost
    and how long the customer waited for it is kept next to the message.

    Everything runs in one thread, except the calls to Stripe, the requests
    for tickets, the store of the conversations, what goes on for as long as a
    reply and the wait for a database that is away. The database answers in less than a
    millisecond, so that thread waits for it.
    """

    def __init__(
        self,
        db: Database,
        payments: Payments,
        tracer: Tracer,
        metrics: Metrics,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self._db = db
        self._payments = payments
        self._tracer = tracer
        self._metrics = metrics
        self._stopping = stopping
        self._news = News()
        self._writing: dict[UnansweredMessage, asyncio.Task[None]] = {}
        self._places = asyncio.Semaphore(MAX_REPLIES)
        self._asking = asyncio.Lock()
        # Stripe can keep the usual threads busy for long, and meanwhile the
        # messages have to be kept and the customers have to see their replies.
        self._line = ready_threads(2, "line")
        self._replies = ready_threads(2, "replies")
        self._listener = ready_threads(1, "news")
        # A copy that starts does not know if the database has just come back.
        self._database_was_away()

    def _database_was_away(self) -> None:
        """Give every copy the time to say that it is there.

        While the database was away, nobody could renew their messages, so the
        ones whose time is up may still have somebody who writes the reply.
        """
        self._trust_silence_from = time.monotonic() + HOLD_SECONDS

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        """Each message of the customer with its reply, None when there is none."""
        return web_conversation(self._db, conversation_id)

    def page(self, conversation_id: str) -> tuple[list[dict[str, Any]], bool]:
        """The same messages, and whether Claude is answering the last one now."""
        return page_of(self._db, conversation_id)

    def unanswered(self, conversation_id: str) -> int | None:
        """The id of the message that waits for a reply, if there is one."""
        return unanswered_message(self._db, conversation_id)

    def full(self) -> bool:
        """Tell whether the line is so long that nobody else can join it."""
        return count_waiting(self._db) >= MAX_WAITING

    def wrote_too_much(self, conversation_id: str) -> bool:
        """Tell whether the customer must wait before they write again."""
        return messages_in_last_hour(self._db, conversation_id) >= MAX_MESSAGES_PER_HOUR

    def answer(self, conversation_id: str, question: str) -> None:
        """Put the message in the line, for the first copy that has a place."""
        add_message(self._db, conversation_id, question)

    def decide(self, message_id: int, decision: Decision) -> bool:
        """Pass on the customer's decision, and tell if a change waited for it."""
        return decide(self._db, message_id, decision.id, decision.confirmed)

    async def follow(
        self, message_id: int, after: int = 0
    ) -> AsyncIterator[ServerSentEvent]:
        """Give each event of a reply that comes after one, from the line to the end.

        Each event has an id. When the connection drops, the browser connects
        again, says the last id it got and goes on from there, whichever copy
        of the page it reaches.
        """
        yield ServerSentEvent(retry=RECONNECT_MILLISECONDS)
        told = None
        with self._news.about(LINE, message_id) as bell:
            while True:
                bell.stop()
                now = await run_in(
                    self._replies, progress_of, self._db, message_id, after
                )
                for after, event in now.events.items():
                    yield ServerSentEvent(
                        event=event.name, data=event.data, id=str(after)
                    )
                if now.over:
                    yield THE_END
                    return
                if now.ahead is not None and now.ahead != told:
                    yield ServerSentEvent(event="waiting", data={"ahead": now.ahead})
                elif now.ahead is None and told is not None and not now.events:
                    # Somebody writes it now, so the customer is not in the line.
                    yield ServerSentEvent(event="start", data={})
                told = now.ahead
                await bell.wait()

    def turn_away(self) -> None:
        """Count a customer whose message was not taken, so it gets no reply."""
        self._metrics.reply_ended(answered=False)

    @contextmanager
    def counting_the_lost(self) -> Iterator[None]:
        """Count the customer too when the database fails before it has the message."""
        try:
            yield
        except psycopg.Error:
            self.turn_away()
            raise

    async def _take_messages(self) -> None:
        """Answer the messages of the line, as many at once as there are places.

        A copy that is stopping takes no more: it could not end the reply, and
        another copy can start it now.
        """
        with self._news.about(LINE) as bell:
            while True:
                await self._places.acquire()
                bell.stop()
                message = None
                try:
                    if not self._stopping():
                        message = await self._take_message()
                except Exception as error:
                    logger.error("The line of messages cannot be read. %s", error)
                    self._database_was_away()
                    await asyncio.sleep(TRY_AGAIN_SECONDS)
                if message is None:
                    self._places.release()
                    await bell.wait()
                    continue
                task = asyncio.create_task(self._write_reply(message))
                self._writing[message] = task
                task.add_done_callback(partial(self._leave_place, message))

    async def _take_message(self) -> UnansweredMessage | None:
        """Take a message, and put it back if the page stops at that moment."""
        fallen_too = time.monotonic() >= self._trust_silence_from
        taking = asyncio.create_task(
            run_in(self._line, take_message, self._db, fallen_too)
        )
        try:
            return await asyncio.shield(taking)
        except asyncio.CancelledError:
            # A thread cannot be stopped, so it may still take one.
            with suppress(Exception):
                if (message := await taking) is not None:
                    let_go(self._db, message)
            raise

    def _leave_place(self, message: UnansweredMessage, task: asyncio.Task[None]) -> None:
        del self._writing[message]
        self._places.release()

    async def _keep_messages(self) -> None:
        """Keep the messages being answered, and stop the replies of the lost ones.

        A message is lost when it could not be renewed in time and somebody took
        it again, who writes the reply now.
        """
        pause = KEEP_EVERY_SECONDS
        while True:
            await asyncio.sleep(pause)
            writing = dict(self._writing)
            try:
                kept = await run_in(self._line, keep, self._db, writing)
            except Exception as error:
                logger.error("The messages were not kept. %s", error)
                self._database_was_away()
                pause = KEEP_AGAIN_SECONDS
                continue
            pause = KEEP_EVERY_SECONDS
            for message, task in writing.items():
                if message not in kept:
                    task.cancel()

    async def _write_reply(self, message: UnansweredMessage) -> None:
        """Answer one message, trace it since it started to wait, and measure it.

        The trace has the ids of the conversation and of the message, to find
        it, and nothing of what the customer wrote. A message that goes back
        to the line, or that another copy took, is not counted here, but what
        it has cost so far is, also when this reply is stopped halfway.
        """
        running = RunningReply(self._db, self._news, self._replies, message)
        now = time.time_ns()
        sent = now - round(message.waited * 1e9)
        with self._tracer.start_as_current_span(
            "reply",
            start_time=sent,
            attributes={
                "gen_ai.conversation.id": message.conversation_id,
                "helpdeskly.message.id": message.id,
            },
        ) as span:
            self._tracer.start_span("wait in line", start_time=sent).end(now)
            saving = asyncio.create_task(running.save_events())
            answered = None
            with metered() as bill:
                try:
                    answered = await self._answer(message, running)
                except Exception:
                    logger.exception("The end of a reply was not saved")
                    answered = False
                finally:
                    saving.cancel()
                    self._measure(message, running.stopwatch, bill, answered)
            if answered is not None:
                self._metrics.reply_ended(answered=answered)
            if not answered:
                span.set_status(StatusCode.ERROR)

    def _measure(
        self,
        message: UnansweredMessage,
        stopwatch: Stopwatch,
        bill: Bill,
        answered: bool | None,
    ) -> None:
        """Keep what a reply cost and how long it took, also when it failed.

        The customer already has the reply, so a problem here goes to the log
        and changes nothing for them.
        """
        count_cost(self._metrics, bill)
        if answered and stopwatch.to_first_text is not None:
            self._metrics.first_text_after(stopwatch.to_first_text)
        try:
            save_measures(
                self._db, message.id, bill.total(), stopwatch, answered is not None
            )
        except psycopg.Error:
            logger.exception("What a reply cost was not saved")

    async def _answer(
        self, message: UnansweredMessage, running: RunningReply
    ) -> bool | None:
        """Save the reply to one message, only when it is complete, and tell if it is.

        When it is not, the log says why, for the shop's team. The customer
        only sees that there is no reply. The message waits no more either:
        the API was already tried several times. But when something stops
        Claude Code, or the database is away, the message goes back to the
        line, to be answered again from the start, and this returns None. So
        it does when another copy took the message, and answers it.
        """
        try:
            if message.is_over:
                logger.error("Message %d was left without a reply.", message.id)
            else:
                reply = await self._ask(message, running)
                if reply is not None:
                    return await self._save(save_reply, message, reply) or None
        except (AgentStopped, ClaudeSDKError) as error:
            logger.error(explain_agent_error(error))
            await self._save(let_go, message)
            return None
        except AgentError as error:
            logger.error(explain_agent_error(error))
        except Exception as error:
            if database_is_away(error):
                logger.error("A message waits for the database. %s", error)
                await self._save(let_go, message)
                return None
            logger.exception("The page could not answer a customer")
        return False if await self._save(give_up, message) else None

    async def _save[T](self, save: Callable[..., T], *end: Any) -> T:
        """Save how a reply ended, and try again while the database is away.

        Without it, a reply that is ready would be lost, and another one
        written and paid for.
        """
        while True:
            try:
                return save(self._db, *end)
            except psycopg.OperationalError as error:
                logger.error("The end of a reply is not saved yet. %s", error)
                await self._wait_for_database()

    async def _wait_for_database(self) -> None:
        """Wait until the database answers, without stopping the page.

        One message asks in a thread, for all the ones that wait. If each one
        asked on its own, the page would stop for so long that Kubernetes would
        start it again.
        """
        await asyncio.sleep(TRY_AGAIN_SECONDS)
        async with self._asking:
            while not await asyncio.to_thread(database_answers, self._db):
                await asyncio.sleep(TRY_AGAIN_SECONDS)

    async def _ask(
        self, message: UnansweredMessage, running: RunningReply
    ) -> str | None:
        """Ask Claude to answer the message. None means that it did not finish."""
        kept = conversation_exists(self._db, message.conversation_id)
        async with Conversation(
            self._db,
            self._payments,
            confirm=running.confirm,
            store=ConversationStore(self._db, may_save=partial(still_ours, message)),
            resume=message.conversation_id if kept else None,
            new_id=None if kept else message.conversation_id,
            max_retries=API_RETRIES,
            tool_failed=self._metrics.tool_failed,
        ) as conversation:
            answer = await conversation.ask(message.question, watch=running.watch)
        if answer.finished:
            return reply_with_sources(answer.reply)
        logger.error(explain_unfinished_reply(answer))
        return None

    def start(self) -> None:
        """Begin to answer the messages of the line."""
        loop = asyncio.get_running_loop()
        self._listening = loop.run_in_executor(self._listener, self._news.listen, loop)
        self._taking = asyncio.create_task(self._take_messages())
        self._keeping = asyncio.create_task(self._keep_messages())

    async def close(self) -> None:
        """Let the replies being written end, and leave the other messages for later."""
        self._taking.cancel()
        await asyncio.gather(self._taking, return_exceptions=True)
        writing = dict(self._writing)
        if writing:
            await asyncio.wait(writing.values(), timeout=FINISH_SECONDS)
        cut = {message: task for message, task in writing.items() if not task.done()}
        for task in cut.values():
            task.cancel()
        await asyncio.gather(*cut.values(), return_exceptions=True)
        try:
            let_go(self._db, *cut)
        except psycopg.OperationalError as error:
            # Another copy takes them anyway, once their time is up.
            logger.error("The messages were not put back in the line. %s", error)
        self._keeping.cancel()
        self._news.stop()
        await asyncio.gather(self._listening, return_exceptions=True)
        for threads in (self._line, self._replies, self._listener):
            threads.shutdown(wait=False)


def database_is_away(error: Exception) -> bool:
    """Tell whether an error comes from a database that does not answer.

    The Agent SDK wraps the errors of the store it reads a conversation from.
    """
    return isinstance(error, psycopg.OperationalError) or isinstance(
        error.__cause__, psycopg.OperationalError
    )


def database_answers(db: Database) -> bool:
    try:
        with db.connection() as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError:
        return False
    return True


def count_cost(metrics: Metrics, bill: Bill) -> None:
    """Count what is on a bill, and say in the log when a model has no price."""
    metrics.spent(bill)
    if bill.unpriced:
        logger.warning(
            "No price for %s in helpdeskly/pricing.py: the cost leaves it out.",
            ", ".join(sorted(bill.unpriced)),
        )


# FastAPI runs a dependency that is not async in a thread of its own. These wait
# for nothing, so they are async, and a busy page needs no threads for them.
async def chats_of(request: Request) -> Chats:
    return request.app.state.chats


ChatsOfApp = Annotated[Chats, Depends(chats_of)]
ConversationCookie = Annotated[str | None, Cookie(alias=COOKIE)]


def conversation_of(cookie: str) -> str:
    """The id of the conversation that a cookie opens.

    The cookie is a secret, like a key, but the id is not: it is in the
    database, in the handoffs and in the traces. The id is made from the
    cookie with a hash, which only goes one way, so nobody who reads an id
    can work out the cookie and open the conversation with it.
    """
    digest = hashlib.sha256(cookie.encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


async def conversation_of_customer(cookie: ConversationCookie = None) -> str | None:
    """The id of the customer's conversation, or None when they have no cookie."""
    return conversation_of(cookie) if cookie else None


ConversationOfCustomer = Annotated[str | None, Depends(conversation_of_customer)]


async def unanswered_of(
    chats: ChatsOfApp, conversation_id: ConversationOfCustomer
) -> int | None:
    """The id of the customer's message that waits for a reply, if there is one."""
    return chats.unanswered(conversation_id) if conversation_id else None


UnansweredOfCustomer = Annotated[int | None, Depends(unanswered_of)]
LastEventId = Annotated[int, Header(alias="Last-Event-ID", ge=0, le=LAST_ID)]
api = APIRouter(prefix="/api")


@api.get("/conversation")
async def read_conversation(
    chats: ChatsOfApp, conversation_id: ConversationOfCustomer
) -> dict[str, Any]:
    """What the customer and Claude said, and whether Claude is answering now."""
    if conversation_id is None:
        return {"messages": [], "answering": False}
    messages, answering = chats.page(conversation_id)
    return {"messages": messages, "answering": answering}


@api.delete("/conversation", status_code=status.HTTP_204_NO_CONTENT)
async def leave_conversation(response: Response) -> None:
    """Let the customer start another conversation. The shop still keeps this one."""
    response.delete_cookie(COOKIE, httponly=True, samesite="strict")


@api.post("/messages", status_code=status.HTTP_202_ACCEPTED)
async def send_message(
    message: CustomerMessage,
    response: Response,
    chats: ChatsOfApp,
    cookie: ConversationCookie = None,
) -> None:
    """Start to answer the customer. The reply comes through /api/reply.

    A random cookie opens the conversation, so whoever has the cookie has the
    conversation. The code of the page cannot read it (HttpOnly) and other
    sites cannot use it (SameSite). A cookie that did not come from here is
    never taken: the customer gets a new one.

    A conversation can send MAX_MESSAGES_PER_HOUR. Starting another one is
    easy, so the server in front of this one must also limit each address.
    """
    with chats.counting_the_lost():
        if cookie is None or not chats.messages(conversation_of(cookie)):
            cookie = secrets.token_urlsafe()
        conversation_id = conversation_of(cookie)
        if chats.unanswered(conversation_id) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, STILL_ANSWERING)
        if chats.wrote_too_much(conversation_id):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"A conversation takes {MAX_MESSAGES_PER_HOUR} messages an hour.",
            )
        if chats.full():
            chats.turn_away()
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Too many customers are waiting.",
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
        try:
            chats.answer(conversation_id, message.text)
        except StillAnswering as error:
            # Another tab sent one between the two looks.
            raise HTTPException(status.HTTP_409_CONFLICT, STILL_ANSWERING) from error
    response.set_cookie(
        COOKIE,
        cookie,
        max_age=KEEP_CONVERSATIONS_DAYS * 24 * 60 * 60,
        httponly=True,
        samesite="strict",
    )


@api.get("/reply", response_class=EventSourceResponse)
async def follow_reply(
    chats: ChatsOfApp, message_id: UnansweredOfCustomer, last_event_id: LastEventId = 0
) -> AsyncIterable[ServerSentEvent]:
    """Stream the reply while Claude writes it, from its first event.

    A browser that lost the connection gets only what it missed. When there is
    nothing to follow, the reply ended meanwhile.
    """
    if message_id is None:
        yield THE_END
        return
    async for event in chats.follow(message_id, last_event_id):
        yield event


@api.post("/decisions", status_code=status.HTTP_204_NO_CONTENT)
async def decide_change(
    decision: Decision, chats: ChatsOfApp, message_id: UnansweredOfCustomer
) -> None:
    """Make the change the customer was asked about, or leave the order as it was."""
    if message_id is None or not chats.decide(message_id, decision):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No change waits for this.")


@dataclass(frozen=True)
class EndedConversation:
    """What a customer said on the page and got answered since their last ticket."""

    id: str
    last_message_id: int
    turns: list[Turn]


def ended_conversations(db: Database) -> list[EndedConversation]:
    """The conversations that ended and still have messages without a ticket.

    A customer who comes back after a ticket was filed gets another one, with
    the new messages only, as in a chat that goes on another day.
    """
    with db.connection() as conn:
        ended = conn.execute(
            "SELECT session_id, MAX(id) AS last_message_id, "
            "COALESCE(last_message_id, 0) AS in_a_ticket "
            "FROM web_messages LEFT JOIN web_tickets USING (session_id) "
            "WHERE id > COALESCE(last_message_id, 0) "
            "GROUP BY session_id, in_a_ticket "
            "HAVING MAX(stored_at) < now() - make_interval(mins => %s) "
            "ORDER BY last_message_id",
            (CONVERSATION_ENDS_AFTER_MINUTES,),
        ).fetchall()
        return [
            EndedConversation(
                row["session_id"],
                row["last_message_id"],
                [
                    Turn(message["question"], message["reply"])
                    for message in conn.execute(
                        "SELECT question, reply FROM web_messages "
                        "WHERE session_id = %s AND id > %s AND id <= %s "
                        "AND reply IS NOT NULL ORDER BY id",
                        (
                            row["session_id"],
                            row["in_a_ticket"],
                            row["last_message_id"],
                        ),
                    )
                ],
            )
            for row in ended
        ]


def close_conversation(
    db: Database, ended: EndedConversation, ticket: Ticket | None
) -> None:
    """Save the ticket, if there is one, and ask Claude for no other."""
    with db.connection() as conn:
        if ticket is not None:
            storage.insert_ticket(conn, *questions_and_replies(ended.turns), ticket)
        conn.execute(
            "INSERT INTO web_tickets (session_id, last_message_id) "
            "VALUES (%s, %s) ON CONFLICT (session_id) DO UPDATE SET "
            "last_message_id = excluded.last_message_id",
            (ended.id, ended.last_message_id),
        )


async def file_tickets(
    db: Database, client: anthropic.Anthropic, metrics: Metrics
) -> None:
    """File the ticket of each conversation that ended, and count what it cost.

    The ticket only counts what customers ask about: what a person must
    answer was handed off during the conversation. When the API fails, the
    conversation is tried again next time. When Claude's answer is not a
    ticket, or it cannot be saved, there is none, or the same conversation
    could be paid for again every hour. Whatever happens to one, the others
    get their ticket all the same, except when the database is away: then no
    other is paid for, and all of them are tried again next time. The request
    runs in a thread of its own, so the customers do not wait for it.
    """
    for ended in ended_conversations(db):
        try:
            ticket = None
            if ended.turns:
                with metered() as bill:
                    try:
                        ticket = await asyncio.to_thread(
                            write_ticket, client, ended.turns
                        )
                    finally:
                        count_cost(metrics, bill)
            close_conversation(db, ended, ticket)
        except (
            anthropic.APIStatusError,
            anthropic.APIConnectionError,
            WorkloadIdentityError,
        ) as error:
            logger.error(
                "No ticket filed, it will be tried again. %s", explain_api_error(error)
            )
        except TicketNotFiled as error:
            logger.error("No ticket filed. %s", error)
            close_conversation(db, ended, None)
        except psycopg.OperationalError:
            raise
        except Exception:
            logger.exception("No ticket filed")
            close_conversation(db, ended, None)


async def keep_tidy(
    db: Database, client: anthropic.Anthropic, metrics: Metrics
) -> None:
    """File tickets and delete old conversations, now and every TIDY_EVERY_SECONDS."""
    while True:
        try:
            with only_one(Lock.TIDY) as free:
                if free:
                    try:
                        await file_tickets(db, client, metrics)
                    except Exception:
                        logger.exception("The tickets were not filed")
                    forget_old_conversations(db)
        except Exception:
            logger.exception("The page was not tidied")
        await asyncio.sleep(TIDY_EVERY_SECONDS)


@contextmanager
def only_one(lock: Lock) -> Iterator[bool]:
    """Tell whether no other copy of the page has the lock, and hold it if so.

    Two copies that file tickets at the same time would pay twice for each. It
    takes minutes, too long for a transaction, so the lock belongs to a
    connection that does nothing else. PostgreSQL frees it when the server
    ends, however it ends. When the computer of the server is gone without a
    word, PostgreSQL finds out in a minute, and not in the 2 hours it would
    take by default.
    """
    with psycopg.connect(
        storage.database_url(),
        autocommit=True,
        connect_timeout=storage.TIMEOUT_SECONDS,
        options="-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 "
        "-c tcp_keepalives_count=3",
    ) as conn:
        [free] = conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()
        yield free


def create_app(
    client: anthropic.Anthropic,
    payments: Payments,
    stopping: Callable[[], bool] = lambda: False,
) -> FastAPI:
    """The chat page and the API behind it.

    The tickets are written with client, and the refunds go to payments. While
    stopping says that the server was told to stop, no message is taken. The
    last spans and metrics leave when the app closes, because the process may
    end with it.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with (
            storage.open_database() as db,
            open_tracer() as tracer,
            open_metrics(db) as metrics,
        ):
            app.state.chats = chats = Chats(
                db, payments, tracer, metrics, stopping
            )
            chats.start()
            tidying = asyncio.create_task(keep_tidy(db, client, metrics))
            try:
                yield
            finally:
                tidying.cancel()
                await chats.close()

    # The page is for customers, so it does not publish a description of its API.
    app = FastAPI(lifespan=lifespan, openapi_url=None)

    @app.middleware("http")
    async def add_security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    app.include_router(api)
    app.mount("/", StaticFiles(directory=PAGE, html=True))
    return app