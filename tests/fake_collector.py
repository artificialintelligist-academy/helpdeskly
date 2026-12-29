"""A fake place to send traces and metrics to, on this computer, which keeps them."""

import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Span


class FakeCollector:
    """What Helpdeskly and Claude Code sent, as it came: the spans and the bytes."""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.metrics_received: list[bytes] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def spans(self) -> list[Span]:
        """Every span, in the order they started."""
        spans = [
            span
            for body in self.received
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        ]
        return sorted(spans, key=lambda span: span.start_time_unix_nano)

    @property
    def metrics(self) -> dict[tuple[str, ...], float]:
        """The last value of each metric, by its name and its labels.

        The value of one that groups what it counts, such as the first text of
        the replies, is how many it has counted.
        """
        return {
            (metric.name, *(label.value.string_value for label in point.attributes)): (
                point.count
                if metric.HasField("histogram")
                else getattr(point, point.WhichOneof("value"))
            )
            for body in self.metrics_received
            for resource in ExportMetricsServiceRequest.FromString(
                body
            ).resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in (
                *metric.sum.data_points,
                *metric.gauge.data_points,
                *metric.histogram.data_points,
            )
        }

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                if self.headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path == "/v1/traces":
                    collector.received.append(body)
                elif self.path == "/v1/metrics":
                    collector.metrics_received.append(body)
                self.send_response(200)
                self.send_header("content-type", "application/x-protobuf")
                self.send_header("content-length", "0")
                self.end_headers()

        return Handler