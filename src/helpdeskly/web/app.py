"""The shop's chat page: the same agent, answering customers in their browser."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anthropic
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from helpdeskly.db import storage
from helpdeskly.observability.tracing import open_tracer
from helpdeskly.shop.payments import Payments
from helpdeskly.web.metrics import open_metrics
from helpdeskly.web.replies import Chats
from helpdeskly.web.routes import api
from helpdeskly.web.tidy import keep_tidy

PAGE = Path(__file__).parent / "page"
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
            app.state.chats = chats = Chats(db, payments, tracer, metrics, stopping)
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