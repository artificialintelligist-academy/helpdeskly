"""The shop's chat page: the same agent, answering customers in their browser."""

import asyncio
import hashlib
import logging
import secrets
import time
import uuid
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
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
    web_conversation,
)
from helpdeskly.measures import Stopwatch, save_measures
from helpdeskly.metrics import Metrics, open_metrics
from helpdeskly.payments import Payments
from helpdeskly.pricing import Bill, metered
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
    UnansweredMessage,
    add_message,
    give_up,
    save_reply,
    start_attempt,
    unanswered_messages,
)

PAGE = Path(__file__).parent / "page"
COOKIE = "helpdeskly_conversation"
MAX_MESSAGE_CHARACTERS = 4000
# Each reply runs a Claude Code of its own, which takes memory and a thread or
# more per processor, and calls the API. So this many are written at once, which
# fits in the limits of the sandbox (compose.yaml), and the others wait in line.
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


class RunningReply:
    """A reply that Claude is writing, which any tab of the customer can follow.

    It keeps every event since it started, so a page that is opened again
    halfway gets all of them, also a change that waits to be confirmed. It
    also times the reply, since the customer sent the message.
    """

    def __init__(self, waited: float = 0) -> None:
        self.stopwatch = Stopwatch(waited)
        self._events: list[ServerSentEvent] = []
        self._ended = False
        self._news = asyncio.Event()
        self._decisions: dict[str, asyncio.Future[bool]] = {}

    def _add(self, event: str, data: dict[str, Any] | None = None) -> None:
        self._events.append(ServerSentEvent(event=event, data=data or {}))
        self._news.set()
        self._news = asyncio.Event()

    async def follow(self) -> AsyncIterator[ServerSentEvent]:
        """Give every event so far, and then each new one, until the end."""
        given = 0
        while True:
            news = self._news
            while given < len(self._events):
                yield self._events[given]
                given += 1
            if self._ended:
                return
            await news.wait()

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

    def wait_in_line(self, ahead: int) -> None:
        """Tell the customer how many others are before them."""
        self._add("waiting", {"ahead": ahead})

    async def confirm(self, change: AddressChange) -> bool:
        """Show the customer a change to their order and wait for their buttons."""
        change_id = str(uuid.uuid4())
        self._decisions[change_id] = asyncio.get_running_loop().create_future()
        self._add("confirm", {"id": change_id, **asdict(change)})
        asked = time.perf_counter()
        try:
            async with asyncio.timeout(CONFIRM_SECONDS):
                return await self._decisions[change_id]
        except TimeoutError:
            return False
        finally:
            self.stopwatch.leave_out(time.perf_counter() - asked)
            del self._decisions[change_id]
            self._add("decided", {"id": change_id})

    def decide(self, decision: Decision) -> bool:
        """Pass on the customer's decision, and tell if a change waited for it."""
        waiting = self._decisions.get(decision.id)
        if waiting is None or waiting.done():
            return False
        waiting.set_result(decision.confirmed)
        return True

    def end(self) -> None:
        """Tell every tab that the reply is over. The conversation says how it ended."""
        self._add("end")
        self._ended = True


class Chats:
    """The conversations of the page: what was said and the replies being written.

    Claude Code runs only while it answers. Each message starts it, goes on
    with the conversation from the database and stops it, so a customer who
    is thinking, or who left, takes no memory. A reply does not depend on
    the page that asked for it: if the customer closes it, Claude finishes,
    and the reply is there when they come back. Nor does it depend on the
    server: a message waits in the database until it is answered, so if the
    server stops halfway, it is answered when the server starts again.

    Only MAX_REPLIES are written at once. The other messages wait in line,
    the oldest first, and each customer sees how many are before them.

    Each reply leaves a trace, which says where its time went: how long it
    waited in line and, from Claude Code, each request to Claude, each tool
    and how long the customer took to confirm a change. The metrics count the
    replies that customers got and the ones they did not. What each reply cost
    and how long the customer waited for it is kept next to the message.

    Everything runs in one thread, except the calls to Stripe, the requests
    for tickets, the store of the conversations and the wait for a database
    that is away. The database answers in less than a millisecond, so that
    thread waits for it.
    """

    def __init__(
        self,
        db: Database,
        payments: Payments,
        tracer: Tracer,
        metrics: Metrics,
    ) -> None:
        self._db = db
        self._payments = payments
        self._tracer = tracer
        self._metrics = metrics
        self._running: dict[str, RunningReply] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._places = asyncio.Semaphore(MAX_REPLIES)
        self._line: list[RunningReply] = []
        self._asking = asyncio.Lock()

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        """Each message of the customer with its reply, None when there is none."""
        return web_conversation(self._db, conversation_id)

    def running(self, conversation_id: str) -> RunningReply | None:
        """The reply Claude is writing in this conversation, if there is one."""
        return self._running.get(conversation_id)

    def full(self) -> bool:
        """Tell whether the line is so long that nobody else can join it."""
        return len(self._running) >= MAX_REPLIES + MAX_WAITING

    def wrote_too_much(self, conversation_id: str) -> bool:
        """Tell whether the customer must wait before they write again."""
        return messages_in_last_hour(self._db, conversation_id) >= MAX_MESSAGES_PER_HOUR

    def answer(self, conversation_id: str, question: str) -> None:
        """Start to answer the customer, without waiting for the reply."""
        self._start(add_message(self._db, conversation_id, question))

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

    def answer_waiting(self) -> None:
        """Start to answer the messages that waited when the server stopped."""
        for message in unanswered_messages(self._db):
            self._start(message)

    def _start(self, message: UnansweredMessage) -> None:
        running = self._running[message.conversation_id] = RunningReply(
            message.waited
        )
        task = asyncio.create_task(self._write_reply(message, running))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @asynccontextmanager
    async def _place(self, running: RunningReply) -> AsyncIterator[None]:
        """Hold one of the places to write a reply, after waiting in line for it."""
        if self._places.locked():
            running.wait_in_line(len(self._line))
            self._line.append(running)
            try:
                with self._tracer.start_as_current_span("wait in line"):
                    await self._places.acquire()
            finally:
                self._line.remove(running)
                for ahead, other in enumerate(self._line):
                    other.wait_in_line(ahead)
        else:
            await self._places.acquire()
        try:
            yield
        finally:
            self._places.release()

    async def _write_reply(
        self, message: UnansweredMessage, running: RunningReply
    ) -> None:
        """Answer one message, trace it since it starts to wait, and measure it.

        The trace has the ids of the conversation and of the message, to find
        it, and nothing of what the customer wrote.
        """
        with self._tracer.start_as_current_span(
            "reply",
            attributes={
                "gen_ai.conversation.id": message.conversation_id,
                "helpdeskly.message.id": message.id,
            },
        ) as span:
            with metered() as bill:
                try:
                    answered = await self._answer(message, running)
                except Exception:
                    logger.exception("The end of a reply was not saved")
                    answered = False
            self._metrics.reply_ended(answered=answered)
            self._measure(message, running.stopwatch, bill, answered)
            if not answered:
                span.set_status(StatusCode.ERROR)

    def _measure(
        self,
        message: UnansweredMessage,
        stopwatch: Stopwatch,
        bill: Bill,
        answered: bool,
    ) -> None:
        """Keep what a reply cost and how long it took, also when it failed.

        The customer already has the reply, so a problem here goes to the log
        and changes nothing for them.
        """
        count_cost(self._metrics, bill)
        if answered and stopwatch.to_first_text is not None:
            self._metrics.first_text_after(stopwatch.to_first_text)
        try:
            save_measures(self._db, message.id, bill.total(), stopwatch)
        except psycopg.Error:
            logger.exception("What a reply cost was not saved")

    async def _answer(self, message: UnansweredMessage, running: RunningReply) -> bool:
        """Save the reply to one message, only when it is complete, and tell if it is.

        When it is not, the log says why, for the shop's team. The customer
        only sees that there is no reply. The message waits no more either:
        the API was already tried several times. But when something stops
        Claude Code, or this server, the message still waits. Ctrl+C stops
        both, and Claude Code may be the first to go. It also waits while the
        database is away, and then it is answered again from the start.
        """
        try:
            async with self._place(running):
                while True:
                    try:
                        if not start_attempt(self._db, message):
                            break
                        reply = await self._ask(message, running)
                    except (AgentStopped, ClaudeSDKError) as error:
                        logger.error(explain_agent_error(error))
                        continue
                    except Exception as error:
                        if not database_is_away(error):
                            raise
                        logger.error("A message waits for the database. %s", error)
                        await self._wait_for_database()
                        continue
                    if reply is None:
                        await self._save(give_up, message)
                        return False
                    await self._save(save_reply, message, reply)
                    return True
                logger.error("Message %d was left without a reply.", message.id)
        except AgentError as error:
            logger.error(explain_agent_error(error))
            await self._save(give_up, message)
        except Exception:
            logger.exception("The page could not answer a customer")
            await self._save(give_up, message)
        finally:
            del self._running[message.conversation_id]
            running.end()
        return False

    async def _save(self, save: Callable[..., None], *end: Any) -> None:
        """Save how a reply ended, and try again while the database is away.

        Without it, the message would wait until the server starts again, and
        be answered then, when the customer has already sent it again.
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
            store=ConversationStore(self._db),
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

    async def close(self) -> None:
        """Stop the replies being written. Their messages wait for the next start."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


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


async def running_reply(
    chats: ChatsOfApp, conversation_id: ConversationOfCustomer
) -> RunningReply:
    """The reply being written in the customer's conversation, or a 404."""
    running = chats.running(conversation_id) if conversation_id else None
    if running is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No reply is being written.")
    return running


RunningReplyOfCustomer = Annotated[RunningReply, Depends(running_reply)]
api = APIRouter(prefix="/api")


@api.get("/conversation")
async def read_conversation(
    chats: ChatsOfApp, conversation_id: ConversationOfCustomer
) -> dict[str, Any]:
    """What the customer and Claude said, and whether Claude is answering now."""
    if conversation_id is None:
        return {"messages": [], "answering": False}
    return {
        "messages": chats.messages(conversation_id),
        "answering": chats.running(conversation_id) is not None,
    }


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
        if chats.running(conversation_id) is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Claude is still answering the last message."
            )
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
        chats.answer(conversation_id, message.text)
    response.set_cookie(
        COOKIE,
        cookie,
        max_age=KEEP_CONVERSATIONS_DAYS * 24 * 60 * 60,
        httponly=True,
        samesite="strict",
    )


@api.get("/reply", response_class=EventSourceResponse)
async def follow_reply(
    running: RunningReplyOfCustomer,
) -> AsyncIterable[ServerSentEvent]:
    """Stream the reply while Claude writes it, from its first event."""
    async for event in running.follow():
        yield event


@api.post("/decisions", status_code=status.HTTP_204_NO_CONTENT)
async def decide(decision: Decision, running: RunningReplyOfCustomer) -> None:
    """Make the change the customer was asked about, or leave the order as it was."""
    if not running.decide(decision):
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
            await file_tickets(db, client, metrics)
        except Exception:
            logger.exception("The tickets were not filed")
        try:
            forget_old_conversations(db)
        except psycopg.Error:
            logger.exception("The old conversations were not deleted")
        await asyncio.sleep(TIDY_EVERY_SECONDS)


class PageAlreadyOpen(Exception):
    """Another server already serves the page of this database."""


@contextmanager
def only_page() -> Iterator[None]:
    """Let one server at a time serve the page of the shop's database.

    A server answers the messages it finds waiting when it starts, and with
    two of them that would include the ones the other is answering. So the
    server holds a lock in the database, over a connection that does nothing
    else. PostgreSQL frees it when the server ends, however it ends. When the
    computer of the server is gone without a word, PostgreSQL finds out in a
    minute, and not in the 2 hours it would take by default.
    """
    with psycopg.connect(
        storage.database_url(),
        autocommit=True,
        connect_timeout=storage.TIMEOUT_SECONDS,
        options="-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 "
        "-c tcp_keepalives_count=3",
    ) as conn:
        [free] = conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (Lock.PAGE,)
        ).fetchone()
        if not free:
            raise PageAlreadyOpen(
                "Another `helpdeskly web` already serves the page of this database."
            )
        yield


def create_app(client: anthropic.Anthropic, payments: Payments) -> FastAPI:
    """The chat page and the API behind it.

    The tickets are written with client, and the refunds go to payments. The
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
            app.state.chats = chats = Chats(db, payments, tracer, metrics)
            chats.answer_waiting()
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