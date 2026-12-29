"""Traces: where the time of each reply went, step by step.

A trace is made of spans, the steps, each with its start, its end and the
step it belongs to. They travel with OpenTelemetry, the standard for them, to
any program that keeps traces, such as Jaeger.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# The standard variable that says where the spans go. Without it, none is made.
ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_ENDPOINT"
# When the server stops, it waits this long for its last spans and metrics to leave.
EXPORT_TIMEOUT_SECONDS = 2
# Who the spans and the metrics come from.
HELPDESKLY = Resource.create({SERVICE_NAME: "helpdeskly"})
# Claude Code makes a span of each request to Claude and of each tool, but only
# when it is told to. It leaves out what the customer and Claude write and what
# the tools get, which are the customers' personal data, unless other variables
# ask for them. Its traces are a beta, so a new version can rename its spans.
CLAUDE_CODE_TRACES = {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
    "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
}


@contextmanager
def open_tracer() -> Iterator[trace.Tracer]:
    """Give what makes Helpdeskly's spans, and send the last ones at the end.

    The spans are sent in the background, a few seconds after they end, so
    nobody waits for them. It is not registered as the tracer of the whole
    program, because then the libraries Helpdeskly uses would add spans of
    their own, such as one for each visit to the page.
    """
    if not os.environ.get(ENDPOINT_VARIABLE):
        yield trace.NoOpTracer()
        return
    provider = TracerProvider(resource=HELPDESKLY)
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(timeout=EXPORT_TIMEOUT_SECONDS))
    )
    try:
        yield provider.get_tracer("helpdeskly")
    finally:
        provider.shutdown()


def claude_code_environment() -> dict[str, str]:
    """The settings Claude Code needs to add its spans to the one that is open.

    The Agent SDK tells it which one that is. When there is none, as in the
    terminal, Claude Code makes no spans either.
    """
    return CLAUDE_CODE_TRACES if trace.get_current_span().is_recording() else {}