"""What the browser can ask the chat page for."""

import hashlib
import secrets
import uuid
from collections.abc import AsyncIterable
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from helpdeskly.chat.conversations import KEEP_CONVERSATIONS_DAYS
from helpdeskly.chat.unanswered import StillAnswering
from helpdeskly.web.replies import MAX_MESSAGES_PER_HOUR, THE_END, Chats, Decision

COOKIE = "helpdeskly_conversation"
MAX_MESSAGE_CHARACTERS = 4000
# When the page turns customers away, they are asked to come back after this.
RETRY_AFTER_SECONDS = 120

STILL_ANSWERING = "Claude is still answering the last message."
# The highest id that the database can give.
LAST_ID = 2**63 - 1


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