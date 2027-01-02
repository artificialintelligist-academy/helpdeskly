"""The replies of the chat page: the line of messages, and Claude answering them."""

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import asdict
from functools import partial
from typing import Any

import psycopg
from claude_agent_sdk import ClaudeSDKError
from fastapi.sse import ServerSentEvent
from opentelemetry.trace import StatusCode, Tracer
from pydantic import BaseModel

from helpdeskly.agent.conversation import (
    AgentError,
    AgentStopped,
    Conversation,
    explain_agent_error,
    explain_unfinished_reply,
    reply_with_sources,
)
from helpdeskly.agent.tools import AddressChange
from helpdeskly.chat.conversations import (
    ConversationStore,
    conversation_exists,
    messages_in_last_hour,
    page_of,
    web_conversation,
)
from helpdeskly.chat.news import LINE, LOOK_EVERY_SECONDS, News
from helpdeskly.chat.reply_events import (
    Event,
    add_events,
    ask_to_confirm,
    decide,
    end_question,
    is_decided,
    progress_of,
)
from helpdeskly.chat.unanswered import (
    HOLD_SECONDS,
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
from helpdeskly.db import storage
from helpdeskly.db.storage import Database
from helpdeskly.observability.measures import Stopwatch, save_measures
from helpdeskly.observability.pricing import Bill, metered
from helpdeskly.shop.payments import Payments
from helpdeskly.web.metrics import Metrics, count_cost

# Each reply runs a Claude Code of its own, which takes memory and a thread or
# more per processor, and calls the API. So each copy of the page writes this many
# at once, which fits in the limits of the sandbox (compose.yaml), and the other
# messages wait in line.
MAX_REPLIES = 15
# Past this many in the line, the wait would take minutes: better say so.
MAX_WAITING = 200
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
THE_END = ServerSentEvent(event="end", data={})

logger = logging.getLogger(__name__)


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
        if not await self._insist(ask_to_confirm, self._message, change_id):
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
        confirmed = await self._insist(end_question, change_id)
        self._add("decided", {"id": change_id})
        return confirmed

    async def _wait_for_decision(self, change_id: str) -> None:
        """Wait until the customer presses a button."""
        with self._news.about(self._message.id) as bell:
            while True:
                bell.stop()
                if await self._insist(is_decided, change_id):
                    return
                await bell.wait()

    async def _insist[T](self, step: Callable[..., T], *args: Any) -> T:
        """Do a step of a change, and try again while the database is away.

        The customer may have said yes, and then the change has to be made. A step
        can be done twice, because the connection can drop once it is saved.
        """
        while True:
            try:
                return await run_in(self._threads, step, self._db, *args)
            except storage.AWAY as error:
                logger.error("A change to an order waits for the database. %s", error)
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

    def _leave_place(
        self, message: UnansweredMessage, task: asyncio.Task[None]
    ) -> None:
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
            except storage.AWAY as error:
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
        self._keeping.cancel()
        self._news.stop()
        try:
            let_go(self._db, *cut)
        except psycopg.Error as error:
            # Another copy takes them anyway, once their time is up.
            logger.error("The messages were not put back in the line. %s", error)
        await asyncio.gather(self._listening, return_exceptions=True)
        for threads in (self._line, self._replies, self._listener):
            threads.shutdown(wait=False)


def database_is_away(error: Exception) -> bool:
    """Tell whether an error comes from a database that is away.

    The Agent SDK wraps the errors of the store it reads a conversation from.
    """
    return isinstance(error, storage.AWAY) or isinstance(error.__cause__, storage.AWAY)


def database_answers(db: Database) -> bool:
    try:
        with db.connection() as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError:
        return False
    return True