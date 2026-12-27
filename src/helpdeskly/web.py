"""The shop's chat page: the same agent, answering customers in their browser."""

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

import anthropic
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
from pydantic import BaseModel, Field

from helpdeskly import storage
from helpdeskly.agent import (
    AgentError,
    Conversation,
    explain_agent_error,
    explain_unfinished_reply,
    reply_with_sources,
)
from helpdeskly.client import explain_api_error
from helpdeskly.conversations import (
    KEEP_CONVERSATIONS_DAYS,
    ConversationStore,
    conversation_exists,
    forget_old_conversations,
    web_conversation,
)
from helpdeskly.payments import Payments
from helpdeskly.ticket_writer import (
    TicketNotFiled,
    Turn,
    questions_and_replies,
    write_ticket,
)
from helpdeskly.tickets import Ticket
from helpdeskly.tools import AddressChange

PAGE = Path(__file__).parent / "page"
COOKIE = "helpdeskly_conversation"
MAX_MESSAGE_CHARACTERS = 4000
# A customer who does not answer keeps the order as it was.
CONFIRM_SECONDS = 300
# Nobody says goodbye on a web page, so a conversation ends when the customer
# has written nothing for this long.
CONVERSATION_ENDS_AFTER_MINUTES = 60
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
    """What the customer writes in the page, which cannot be only blanks."""

    text: Annotated[str, Field(max_length=MAX_MESSAGE_CHARACTERS, pattern=r"\S")]


class Decision(BaseModel):
    """What the customer decided about the change with this id."""

    id: str
    confirmed: bool


class RunningReply:
    """A reply that Claude is writing, which any tab of the customer can follow.

    It keeps every event since it started, so a page that is opened again
    halfway gets all of them, also a change that waits to be confirmed.
    """

    def __init__(self) -> None:
        self._events: list[ServerSentEvent] = []
        self._ended = False
        self._news = asyncio.Event()
        self._decisions: dict[str, asyncio.Future[bool]] = {}

    def _add(self, event: str, data: dict[str, Any] | None = None) -> None:
        number = str(len(self._events) + 1)
        self._events.append(ServerSentEvent(event=event, data=data or {}, id=number))
        self._news.set()
        self._news = asyncio.Event()

    async def follow(self, after: int) -> AsyncIterator[ServerSentEvent]:
        """Give the events after this number, and then each new one, until the end."""
        while True:
            news = self._news
            while after < len(self._events):
                yield self._events[after]
                after += 1
            if self._ended:
                return
            await news.wait()

    def watch(self, event: dict[str, Any]) -> None:
        """Pass on what the customer may see of the API's stream.

        That is the text, and that a tool runs, but not what the tool gets.
        Each response starts from nothing: what Claude writes before it uses
        a tool is not the reply.
        """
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
        self._decisions[change_id] = asyncio.get_running_loop().create_future()
        self._add("confirm", {"id": change_id, **asdict(change)})
        try:
            async with asyncio.timeout(CONFIRM_SECONDS):
                return await self._decisions[change_id]
        except TimeoutError:
            return False
        finally:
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
    and the reply is there when they come back.

    Everything runs in one thread and shares one connection to the database,
    whose transactions never wait for anything halfway.
    """

    def __init__(self, conn: sqlite3.Connection, payments: Payments) -> None:
        self._conn = conn
        self._payments = payments
        self._running: dict[str, RunningReply] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        """Each message of the customer with its reply, None when there is none."""
        return web_conversation(self._conn, conversation_id)

    def running(self, conversation_id: str) -> RunningReply | None:
        """The reply Claude is writing in this conversation, if there is one."""
        return self._running.get(conversation_id)

    def answer(self, conversation_id: str, question: str) -> None:
        """Start to answer the customer, without waiting for the reply."""
        with self._conn:
            message_id = self._conn.execute(
                "INSERT INTO web_messages (session_id, question) VALUES (?, ?)",
                (conversation_id, question),
            ).lastrowid
        running = self._running[conversation_id] = RunningReply()
        task = asyncio.create_task(
            self._write_reply(conversation_id, message_id, question, running)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write_reply(
        self,
        conversation_id: str,
        message_id: int | None,
        question: str,
        running: RunningReply,
    ) -> None:
        """Answer one message and save the reply, only when it is complete.

        When it is not, the log says why, for the shop's team. The customer
        only sees that there is no reply.
        """
        try:
            kept = conversation_exists(self._conn, conversation_id)
            async with Conversation(
                self._conn,
                self._payments,
                confirm=running.confirm,
                store=ConversationStore(self._conn),
                resume=conversation_id if kept else None,
                new_id=None if kept else conversation_id,
            ) as conversation:
                answer = await conversation.ask(question, watch=running.watch)
            if answer.finished:
                with self._conn:
                    self._conn.execute(
                        "UPDATE web_messages SET reply = ? WHERE id = ?",
                        (reply_with_sources(answer.reply), message_id),
                    )
            else:
                logger.error(explain_unfinished_reply(answer))
        except (AgentError, ClaudeSDKError) as error:
            logger.error(explain_agent_error(error))
        except Exception:
            logger.exception("The page could not answer a customer")
        finally:
            del self._running[conversation_id]
            running.end()

    async def close(self) -> None:
        """Stop the replies that are still being written."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


def chats_of(request: Request) -> Chats:
    return request.app.state.chats


ChatsOfApp = Annotated[Chats, Depends(chats_of)]
ConversationCookie = Annotated[str | None, Cookie(alias=COOKIE)]


def running_reply(
    chats: ChatsOfApp, conversation_id: ConversationCookie = None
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
    chats: ChatsOfApp, conversation_id: ConversationCookie = None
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
    conversation_id: ConversationCookie = None,
) -> None:
    """Start to answer the customer. The reply comes through /api/reply.

    The conversation is known by a random id in a cookie, so whoever has the
    cookie has the conversation. The code of the page cannot read it
    (HttpOnly) and other sites cannot use it (SameSite). An id that did not
    come from here is never taken: the customer gets a new one.
    """
    if conversation_id is None or not chats.messages(conversation_id):
        conversation_id = str(uuid.uuid4())
    if chats.running(conversation_id) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Claude is still answering the last message."
        )
    chats.answer(conversation_id, message.text)
    response.set_cookie(
        COOKIE,
        conversation_id,
        max_age=KEEP_CONVERSATIONS_DAYS * 24 * 60 * 60,
        httponly=True,
        samesite="strict",
    )


@api.get("/reply", response_class=EventSourceResponse)
async def follow_reply(
    running: RunningReplyOfCustomer,
    last_event_id: Annotated[int, Header(ge=0)] = 0,
) -> AsyncIterable[ServerSentEvent]:
    """Stream the reply while Claude writes it.

    A browser that lost the connection says the last event it got, and goes
    on from there.
    """
    async for event in running.follow(after=last_event_id):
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


def ended_conversations(conn: sqlite3.Connection) -> list[EndedConversation]:
    """The conversations that ended and still have messages without a ticket.

    A customer who comes back after a ticket was filed gets another one, with
    the new messages only, as in a chat that goes on another day.
    """
    with conn:
        ended = conn.execute(
            "SELECT session_id, MAX(id) AS last_message_id, "
            "COALESCE(last_message_id, 0) AS in_a_ticket "
            "FROM web_messages LEFT JOIN web_tickets USING (session_id) "
            "WHERE id > COALESCE(last_message_id, 0) "
            "GROUP BY session_id HAVING MAX(stored_at) < datetime('now', ?)",
            (f"-{CONVERSATION_ENDS_AFTER_MINUTES} minutes",),
        ).fetchall()
        return [
            EndedConversation(
                row["session_id"],
                row["last_message_id"],
                [
                    Turn(message["question"], message["reply"])
                    for message in conn.execute(
                        "SELECT question, reply FROM web_messages "
                        "WHERE session_id = ? AND id > ? AND id <= ? "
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
    conn: sqlite3.Connection, ended: EndedConversation, ticket: Ticket | None
) -> None:
    """Save the ticket, if there is one, and ask Claude for no other."""
    with conn:
        if ticket is not None:
            storage.insert_ticket(conn, *questions_and_replies(ended.turns), ticket)
        conn.execute(
            "INSERT OR REPLACE INTO web_tickets (session_id, last_message_id) "
            "VALUES (?, ?)",
            (ended.id, ended.last_message_id),
        )


async def file_tickets(conn: sqlite3.Connection, client: anthropic.Anthropic) -> None:
    """File the ticket of each conversation that ended.

    The ticket only counts what customers ask about: what a person must
    answer was handed off during the conversation. When the API fails, the
    conversation is tried again next time. When Claude's answer is not a
    ticket, or it cannot be saved, there is none, or the same conversation
    could be paid for again every hour. Whatever happens to one, the others
    get their ticket all the same. The request runs in a thread of its own,
    so the customers do not wait for it.
    """
    for ended in ended_conversations(conn):
        try:
            ticket = None
            if ended.turns:
                ticket = await asyncio.to_thread(write_ticket, client, ended.turns)
            close_conversation(conn, ended, ticket)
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
            close_conversation(conn, ended, None)
        except Exception:
            logger.exception("No ticket filed")
            close_conversation(conn, ended, None)


async def keep_tidy(conn: sqlite3.Connection, client: anthropic.Anthropic) -> None:
    """File tickets and delete old conversations, now and every TIDY_EVERY_SECONDS."""
    while True:
        try:
            await file_tickets(conn, client)
        except Exception:
            logger.exception("The tickets were not filed")
        try:
            forget_old_conversations(conn)
        except sqlite3.Error:
            logger.exception("The old conversations were not deleted")
        await asyncio.sleep(TIDY_EVERY_SECONDS)


def create_app(client: anthropic.Anthropic, payments: Payments) -> FastAPI:
    """The chat page and the API behind it.

    The tickets are written with client, and the refunds go to payments.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with closing(storage.connect()) as conn:
            app.state.chats = chats = Chats(conn, payments)
            tidying = asyncio.create_task(keep_tidy(conn, client))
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