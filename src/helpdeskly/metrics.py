"""Metrics: a few numbers that say how well the chat page serves the customers.

A trace tells the story of one reply, for whoever looks for it. The metrics
count all of them, so a program can watch them and call the team when
something goes wrong. They also travel with OpenTelemetry, to any program that
keeps metrics, such as Prometheus. The alerts are in sandbox/alerts.yml.
"""

import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import CallbackOptions, Meter, NoOpMeter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

from helpdeskly import storage
from helpdeskly.agent import REPLY_REQUEST
from helpdeskly.pricing import Bill
from helpdeskly.ticket_writer import TICKET_REQUEST
from helpdeskly.tools import SHOP_TOOLS
from helpdeskly.tracing import EXPORT_TIMEOUT_SECONDS, HELPDESKLY

# The standard variable that says where the metrics go. Without it, none is sent.
METRICS_ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"
EXPORT_EVERY_SECONDS = 15
# The first text of a reply is counted by how long it took, in these groups of
# seconds. The alert about slow replies needs one that ends at 10.
FIRST_TEXT_GROUPS = (1, 2, 3, 4, 5, 7, 10, 15, 30, 60, 120)


class Metrics:
    """What the chat page counts. None of it says who the customers are.

    Every counter starts at 0, for each value it can have. An alert looks at
    how much a counter went up, and one that appears for the first time with a
    1 did not go up, so the first failure would call nobody.
    """

    def __init__(self, meter: Meter) -> None:
        self._replies = meter.create_counter(
            "helpdeskly.replies",
            description="Messages of customers that were answered or left without a reply.",
        )
        self._tool_failures = meter.create_counter(
            "helpdeskly.tool.failures",
            description="Calls to a tool of the shop that failed.",
        )
        self._cost = meter.create_counter(
            "helpdeskly.cost.dollars",
            description="What the requests to Claude cost, in US dollars.",
        )
        self._first_text = meter.create_histogram(
            "helpdeskly.reply.first_text",
            unit="s",
            description="How long customers waited for the first text of a reply.",
            explicit_bucket_boundaries_advisory=FIRST_TEXT_GROUPS,
        )
        for request in (REPLY_REQUEST, TICKET_REQUEST):
            self._cost.add(0.0, {"request": request})
        for outcome in ("answered", "failed"):
            self._replies.add(0, {"outcome": outcome})
        for shop_tool in SHOP_TOOLS:
            self._tool_failures.add(0, {"tool": shop_tool.name})
        meter.create_observable_gauge(
            "helpdeskly.messages.longest_wait",
            [
                reading(
                    "SELECT COALESCE(MAX(unixepoch() - unixepoch(stored_at)), 0) "
                    "FROM unanswered_messages JOIN web_messages ON id = message_id"
                )
            ],
            unit="s",
            description="How long the oldest message without a reply has waited.",
        )
        meter.create_observable_gauge(
            "helpdeskly.handoffs.open",
            [reading("SELECT COUNT(*) FROM handoffs WHERE answered_at IS NULL")],
            description="Questions that wait for a person of the team.",
        )

    def reply_ended(self, *, answered: bool) -> None:
        """Count a message that was answered, or that was left without a reply."""
        self._replies.add(1, {"outcome": "answered" if answered else "failed"})

    def first_text_after(self, seconds: float) -> None:
        """Count how long a customer waited for the first text of their reply."""
        self._first_text.record(seconds)

    def spent(self, bill: Bill) -> None:
        """Add up what the requests on a bill cost, by kind of request."""
        for request, dollars in bill.dollars.items():
            self._cost.add(float(dollars), {"request": request})

    def tool_failed(self, name: str) -> None:
        """Count a tool that failed.

        Claude says so politely and the customer gets a reply, so nothing else
        would show it.
        """
        self._tool_failures.add(1, {"tool": name})


def reading(query: str) -> Callable[[CallbackOptions], Iterable[Observation]]:
    """Ask the database for a number each time the metrics are sent.

    They are sent from a thread of their own, so it opens a connection of its
    own too.
    """

    def observe(options: CallbackOptions) -> Iterable[Observation]:
        with closing(storage.connect_read_only()) as conn:
            [number] = conn.execute(query).fetchone()
        return [Observation(number)]

    return observe


@contextmanager
def open_metrics() -> Iterator[Metrics]:
    """Give what counts, and send the numbers every EXPORT_EVERY_SECONDS.

    They are sent in the background, so nobody waits for them. As with the
    traces, this is not registered for the whole program, because then the
    libraries Helpdeskly uses would add numbers of their own.
    """
    if not os.environ.get(METRICS_ENDPOINT_VARIABLE):
        yield Metrics(NoOpMeter("helpdeskly"))
        return
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(timeout=EXPORT_TIMEOUT_SECONDS),
        export_interval_millis=EXPORT_EVERY_SECONDS * 1000,
    )
    provider = MeterProvider([reader], resource=HELPDESKLY)
    try:
        metrics = Metrics(provider.get_meter("helpdeskly"))
        # The zeros leave now, before a reply can fail and turn one into a 1.
        provider.force_flush()
        yield metrics
    finally:
        provider.shutdown()