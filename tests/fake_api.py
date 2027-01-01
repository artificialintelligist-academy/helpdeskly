"""A fake Anthropic API on this computer, for the tests that run Claude Code.

The Agent SDK runs Claude Code in a process of its own, which calls the API
over HTTP. Pointing ANTHROPIC_BASE_URL at this server makes it call here
instead, so the tests run the real Claude Code without the internet. The
server answers each request with the next response of its script, streamed
when the request asks for a stream, and keeps every request it got.
"""

import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fakes import REQUEST_ID, stream_events


@dataclass(frozen=True)
class FakeError:
    """An error response, as the API sends it."""

    status: int
    type: str
    message: str


class FakeApi:
    """The API's answers, in order, and the requests it got."""

    def __init__(self) -> None:
        self.responses: list[dict | FakeError] = []
        self.requests: list[dict] = []
        # Clear it to make the API wait before it answers, until it is set again.
        self.ready = threading.Event()
        self.ready.set()
        # From this request on, counting from 1, it waits in the same way.
        self.hold_from: int | None = None
        # Clear it to make a stream stop after each piece of text, in the same way.
        self.go_on = threading.Event()
        self.go_on.set()
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def reply(self, *responses: dict | FakeError) -> None:
        """Answer the next requests with these responses, in order."""
        self.responses.extend(responses)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _next(self, request: dict) -> dict | FakeError:
        with self._lock:
            self.requests.append(request)
            if self.hold_from is not None and len(self.requests) >= self.hold_from:
                self.ready.clear()
            if not self.responses:
                return FakeError(500, "api_error", "The fake API has no response left")
            response = self.responses.pop(0)
            if isinstance(response, FakeError):
                return response
            # Like the real API, every response has an id of its own.
            return {**response, "id": f"msg_01HelpdesklyTest{len(self.requests):02d}"}

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                response = api._next(body)
                api.ready.wait(timeout=30)
                if isinstance(response, FakeError):
                    self.send_json(
                        response.status,
                        {
                            "type": "error",
                            "error": {
                                "type": response.type,
                                "message": response.message,
                            },
                            "request_id": REQUEST_ID,
                        },
                    )
                elif body.get("stream"):
                    self.send_events(stream_events(response))
                else:
                    self.send_json(200, response)

            def send_json(self, status: int, data: dict) -> None:
                content = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(content)))
                self.send_header("request-id", REQUEST_ID)
                self.end_headers()
                self.wfile.write(content)

            def send_events(self, events: list[dict]) -> None:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("request-id", REQUEST_ID)
                self.end_headers()
                for event in events:
                    line = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                    self.wfile.write(line.encode())
                    if event.get("delta", {}).get("type") == "text_delta":
                        api.go_on.wait(timeout=30)

        return Handler