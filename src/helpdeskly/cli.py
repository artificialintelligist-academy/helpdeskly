"""The helpdeskly command: answer customers and look after the shop."""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from contextlib import suppress
from decimal import Decimal
from pathlib import Path

import anthropic
import psycopg
import stripe
import uvicorn
from claude_agent_sdk import ClaudeSDKError

from helpdeskly.agent.attachments import (
    AttachmentBlock,
    AttachmentNotSupported,
    check_attachments,
    uploaded_attachments,
)
from helpdeskly.agent.client import (
    API_KEY_VARIABLE,
    explain_api_error,
    make_client,
    reply_text,
)
from helpdeskly.agent.conversation import (
    COMPACT_AT_TOKENS,
    AgentError,
    Answer,
    Conversation,
    explain_agent_error,
    explain_unfinished_reply,
    reply_with_sources,
)
from helpdeskly.agent.ticket_writer import (
    TicketNotFiled,
    Turn,
    questions_and_replies,
    write_ticket,
)
from helpdeskly.agent.tools import AddressChange
from helpdeskly.chat.conversations import (
    KEEP_CONVERSATIONS_DAYS,
    ConversationStore,
    conversation_exists,
    forget_old_conversations,
)
from helpdeskly.chat.reply_events import progress_of
from helpdeskly.db import storage
from helpdeskly.db.migrate import migrate
from helpdeskly.mcp_server import serve
from helpdeskly.observability.measures import WORST, report, spread_of
from helpdeskly.observability.pricing import dollars
from helpdeskly.shop.handoffs import mark_answered, open_handoffs
from helpdeskly.shop.orders import format_price, orders_without_payment, set_payment
from helpdeskly.shop.payments import (
    CHECKOUT_KEY_VARIABLE,
    STRIPE_KEY_VARIABLE,
    Payments,
    StripePayments,
    make_stripe_client,
    pay,
)
from helpdeskly.shop.seed import add_test_orders
from helpdeskly.shop.tickets import (
    add_ticket,
    count_tickets,
    count_tickets_needing_person,
)
from helpdeskly.web.app import create_app

logger = logging.getLogger("helpdeskly")

EXIT_WORD = "exit"
PROMPT = "> "
CONFIRM_PROMPT = "Confirm? [y/N] "
YES = ("y", "yes")
WEB_HOST = "127.0.0.1"
WEB_PORT = 8000
# How long the requests that are open may take to end when the page stops.
WEB_SHUTDOWN_SECONDS = 10


# The keys Helpdeskly needs to answer customers: Claude's and Stripe's.
AGENT_KEYS = (API_KEY_VARIABLE, STRIPE_KEY_VARIABLE)


def keys_are_set(*variables: str) -> bool:
    """Tell whether the keys are set, explaining how to fix it when one is not."""
    missing = [variable for variable in variables if not os.environ.get(variable)]
    for variable in missing:
        print(f"{variable}: missing", file=sys.stderr)
    if missing:
        print(
            "Copy .env.example to .env, paste your keys there and run: "
            "uv run --env-file .env helpdeskly doctor",
            file=sys.stderr,
        )
    return not missing


def doctor() -> int:
    """Check the configuration without ever showing a secret."""
    if not keys_are_set(*AGENT_KEYS):
        return 1
    for variable in AGENT_KEYS:
        print(f"{variable}: set ({len(os.environ[variable])} characters)")
    return 0


def migrate_database() -> int:
    """Create the tables of the database, or change the ones an older version left."""
    migrate()
    print("The database is up to date.")
    return 0


def seed() -> int:
    """Load the test shop's orders into an empty database."""
    with storage.open_database() as db:
        added = add_test_orders(db)
    if added:
        print(f"Added {added} test orders.")
    else:
        print("The database already has orders, nothing to add.")
    return 0


def pay_test_orders(checkout: stripe.StripeClient | None) -> int:
    """Pay in Stripe for the orders that have no payment yet, as their customers did.

    It uses the checkout's key, not Helpdeskly's, and Stripe's test card,
    which only a sandbox accepts. Each payment is recorded as soon as it is
    made, so running it again pays only the orders still without one.
    """
    if checkout is None:
        if not keys_are_set(CHECKOUT_KEY_VARIABLE):
            return 1
        checkout = make_stripe_client(os.environ[CHECKOUT_KEY_VARIABLE])
    with storage.open_database() as db:
        orders = orders_without_payment(db)
        if not orders:
            print("Every order already has a payment, nothing to pay.")
        for order in orders:
            try:
                payment_id = pay(checkout, order)
            except stripe.StripeError as error:
                print(
                    f"Stripe could not pay order {order.number}: {error}",
                    file=sys.stderr,
                )
                return 1
            set_payment(db, order.number, payment_id)
            print(
                f"Paid order {order.number}: "
                f"{format_price(order.total_cents)} with {payment_id}."
            )
    return 0


def payments_of(stripe_client: stripe.StripeClient | None) -> Payments:
    """Helpdeskly's payments in Stripe, with its own key unless given a client."""
    return StripePayments(
        stripe_client or make_stripe_client(os.environ[STRIPE_KEY_VARIABLE])
    )


def ask(
    question: str,
    attachments: Sequence[Path],
    client: anthropic.Anthropic | None,
    stripe_client: stripe.StripeClient | None,
) -> int:
    """Answer one customer message and file a ticket for the conversation.

    The files the customer attached are checked before anything is sent.
    They are uploaded for this conversation only and deleted once Claude has
    answered. It warns and files no ticket when the reply is not complete.
    When the ticket cannot be filed, the customer keeps the reply already
    printed and Helpdeskly says why on the error output. Before Claude
    changes an order, the customer confirms the change in the terminal.
    """
    if not keys_are_set(*AGENT_KEYS):
        return 1
    try:
        check_attachments(attachments)
    except AttachmentNotSupported as error:
        print(error, file=sys.stderr)
        return 1
    client = client or make_client()
    payments = payments_of(stripe_client)
    with storage.open_database() as db:
        try:
            with uploaded_attachments(client, attachments) as files:
                answer = asyncio.run(answer_once(db, payments, question, files))
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
            print(explain_api_error(error), file=sys.stderr)
            return 1
        except (AgentError, ClaudeSDKError) as error:
            print(explain_agent_error(error), file=sys.stderr)
            return 1
        if not show_reply(answer):
            return 1
        return file_ticket(client, db, [Turn(question, reply_text(answer.reply))])


async def answer_once(
    db: storage.Database,
    payments: Payments,
    question: str,
    attachments: Sequence[AttachmentBlock],
) -> Answer:
    """Answer a conversation of a single message, with the files attached to it."""
    async with Conversation(db, payments, confirm=confirm_in_terminal) as conversation:
        return await conversation.ask(question, attachments)


def chat(
    client: anthropic.Anthropic | None,
    stripe_client: stripe.StripeClient | None,
    resume: str | None,
) -> int:
    """Hold a conversation with a customer until they write exit or press Ctrl+D.

    Claude keeps the whole conversation. When it has grown past
    COMPACT_AT_TOKENS, it is summarized before Claude answers the next
    message, so it never outgrows the context window. Before Claude changes
    an order, the customer confirms the change in the chat. If a reply fails
    or is not complete, the chat ends with code 1. Either way, the turns
    answered in this chat get one ticket.

    The conversation is kept in the database, and the chat ends saying how
    to go on with it another day: with resume set to its id. Conversations
    untouched for KEEP_CONVERSATIONS_DAYS are deleted before the chat starts.
    """
    if not keys_are_set(*AGENT_KEYS):
        return 1
    client = client or make_client()
    payments = payments_of(stripe_client)
    turns: list[Turn] = []
    with storage.open_database() as db:
        forget_old_conversations(db)
        if resume is not None and not conversation_exists(db, resume):
            print(
                f"There is no conversation {resume}. Conversations are kept "
                f"for {KEEP_CONVERSATIONS_DAYS} days after their last message.",
                file=sys.stderr,
            )
            return 1
        print(f"Write {EXIT_WORD} or press Ctrl+D to end the chat.", file=sys.stderr)
        try:
            exit_code = asyncio.run(hold_chat(db, payments, turns, resume))
        except (AgentError, ClaudeSDKError) as error:
            print(explain_agent_error(error), file=sys.stderr)
            exit_code = 1
        if not turns:
            return exit_code
        return file_ticket(client, db, turns) or exit_code


async def hold_chat(
    db: storage.Database,
    payments: Payments,
    turns: list[Turn],
    resume: str | None,
) -> int:
    """Answer each message of the customer, adding the turns answered to turns.

    Nothing is started until the customer writes the first message, so a chat
    without messages calls nobody. Once the conversation is kept, the chat
    ends saying how to go on with it, also when a reply fails.
    """
    question = await asyncio.to_thread(read_customer_message)
    if question is None:
        return 0
    async with Conversation(
        db,
        payments,
        confirm=confirm_in_terminal,
        store=ConversationStore(db),
        resume=resume,
    ) as conversation:
        try:
            return await answer_each_message(conversation, question, turns)
        finally:
            if conversation_exists(db, conversation.id):
                print(
                    "To go on with this conversation later, run: "
                    f"helpdeskly chat --resume {conversation.id}",
                    file=sys.stderr,
                )


async def answer_each_message(
    conversation: Conversation, question: str | None, turns: list[Turn]
) -> int:
    """Answer the customer until they end the chat or a reply fails."""
    while question is not None:
        answer = await conversation.ask(question)
        if answer.summarized:
            print(
                "Summarized the conversation: it had grown past "
                f"{COMPACT_AT_TOKENS} tokens.",
                file=sys.stderr,
            )
        if not show_reply(answer):
            return 1
        turns.append(Turn(question, reply_text(answer.reply)))
        question = await asyncio.to_thread(read_customer_message)
    return 0


def read_customer_message() -> str | None:
    """Wait for the customer's next message, or None when they end the chat."""
    while True:
        try:
            message = input(PROMPT).strip()
        except EOFError:
            print()
            return None
        if message.lower() == EXIT_WORD:
            return None
        if message:
            return message


async def confirm_in_terminal(change: AddressChange) -> bool:
    """Show the customer a change to their order and wait for their answer.

    Only y or yes makes the change. Anything else keeps the order as it was,
    and so does Ctrl+D.
    """
    print(
        f"Helpdeskly wants to send order {change.order_number} to another address.\n"
        f"  From: {change.old_address}\n"
        f"  To:   {change.new_address}"
    )
    try:
        answer = await asyncio.to_thread(input, CONFIRM_PROMPT)
    except EOFError:
        print()
        return False
    return answer.strip().casefold() in YES


def show_reply(answer: Answer) -> bool:
    """Print Claude's reply and tell whether it is complete, warning when it is not."""
    if not answer.finished:
        print(explain_unfinished_reply(answer), file=sys.stderr)
        return False
    print(reply_with_sources(answer.reply))
    if answer.answered_by_fallback:
        print(
            f"Answered by the fallback model {answer.reply.model}.", file=sys.stderr
        )
    return True


def file_ticket(
    client: anthropic.Anthropic, db: storage.Database, turns: Sequence[Turn]
) -> int:
    """File one ticket for the conversation and return the exit code.

    When the ticket cannot be filed, Helpdeskly says why on the error output.
    The ticket keeps the customer's messages and the replies, each set
    separated by blank lines.
    """
    try:
        ticket = write_ticket(client, turns)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
        print(f"No ticket filed. {explain_api_error(error)}", file=sys.stderr)
        return 1
    except TicketNotFiled as error:
        print(f"No ticket filed. {error}", file=sys.stderr)
        return 1
    add_ticket(db, *questions_and_replies(turns), ticket)
    return 0


def web(
    client: anthropic.Anthropic | None,
    stripe_client: stripe.StripeClient | None,
    host: str,
    port: int,
    keep_serving: int,
) -> int:
    """Serve the chat page until someone stops it with Ctrl+C.

    When it is told to stop, it goes on for keep_serving seconds, so whoever
    shares out the customers among several copies has time to notice.
    """
    if not keys_are_set(*AGENT_KEYS):
        return 1
    # The page opens the database on its own. This says first, and clearly, if
    # there is none or its tables are missing or old.
    with storage.open_database() as db:
        progress_of(db, message_id=0)
    app = create_app(
        client or make_client(),
        payments_of(stripe_client),
        stopping=lambda: server.should_exit,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            server_header=False,
            timeout_lame_duck=keep_serving,
            timeout_graceful_shutdown=WEB_SHUTDOWN_SECONDS,
        )
    )
    with suppress(KeyboardInterrupt):
        server.run()
    return 0 if server.started else 1


def tickets() -> int:
    """Count the tickets filed so far, by category."""
    with storage.open_database() as db:
        counts = count_tickets(db)
        needing_person = count_tickets_needing_person(db)
    print(f"Tickets: {sum(counts.values())}")
    for category, count in counts.items():
        print(f"  {category}: {count}")
    print(f"Need a person: {needing_person}")
    return 0


def handoffs(answered: int | None) -> int:
    """List the questions that wait for the team, or take one off the list."""
    with storage.open_database() as db:
        if answered is not None:
            if not mark_answered(db, answered):
                print(f"No open handoff has the id {answered}.", file=sys.stderr)
                return 1
            print(f"Handoff {answered} is answered.")
            return 0
        waiting = open_handoffs(db)
    print(f"Waiting for the team: {len(waiting)}")
    for handoff in waiting:
        print(f"\n#{handoff.id}, {handoff.created_at} UTC, reply to {handoff.reply_to}")
        if handoff.order_number is not None:
            match = "was" if handoff.placed_with_reply_to else "was NOT"
            print(f"Order {handoff.order_number}, which {match} placed with that email")
        print(handoff.summary)
    return 0


def costs(hours: int | None) -> int:
    """Say what the conversations of the chat page cost and how long customers waited.

    It counts the messages of the last hours, or every one the shop keeps when
    no hours are given. Each conversation has the same id as in its traces, so
    the worst ones can be opened there to see why.
    """
    if hours is None:
        hours, period = KEEP_CONVERSATIONS_DAYS * 24, f"{KEEP_CONVERSATIONS_DAYS} days"
    else:
        period = "hour" if hours == 1 else f"{hours} hours"
    with storage.open_database() as db:
        measured = report(db, hours)
    print(
        f"Conversations of the last {period}: "
        f"{len(measured.conversations)}, {dollars(measured.cost)} in total"
    )
    # When the API fails, a conversation can cost nothing. Many of those would
    # hide what a normal one costs.
    paid = [float(each.cost) for each in measured.conversations if each.cost]
    if paid:
        cost = spread_of(paid)
        print(
            f"Cost of a conversation: {dollars(Decimal(cost.typical))}, "
            f"and 1 in 10 is over {dollars(Decimal(cost.high))}"
        )
    if measured.replies:
        first_text = spread_of([reply.first_text for reply in measured.replies])
        total = spread_of([reply.total for reply in measured.replies])
        print(
            f"First text of a reply: {first_text.typical:.1f} s, "
            f"and 1 in 10 is over {first_text.high:.1f} s"
        )
        print(
            f"Whole reply: {total.typical:.1f} s, "
            f"and 1 in 10 is over {total.high:.1f} s"
        )
    if measured.conversations:
        print("\nThe most expensive conversations:")
        for each in measured.conversations[:WORST]:
            print(
                f"  {dollars(each.cost)}, messages: {each.messages}, "
                f"{each.conversation}"
            )
    if measured.replies:
        print("\nThe slowest replies:")
        for reply in measured.replies[:WORST]:
            print(
                f"  first text {reply.first_text:.1f} s, whole {reply.total:.1f} s, "
                f"{reply.conversation}"
            )
    return 0


def mcp() -> int:
    """Serve the shop's lookups to an assistant of the team, which starts this command.

    It needs no key: the assistant brings its own model, and nothing here
    moves money.
    """
    asyncio.run(serve())
    return 0


def configure_logging(verbose: bool) -> None:
    """Send Helpdeskly's log to the error output.

    Problems are always logged. Each request to Claude is logged only when
    verbose is set. The level goes on the package's logger, which the logger
    of every module of Helpdeskly inherits.
    """
    logging.basicConfig(format="%(message)s")
    logger.setLevel(logging.INFO if verbose else logging.WARNING)


def main(
    argv: list[str] | None = None,
    client: anthropic.Anthropic | None = None,
    stripe_client: stripe.StripeClient | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="helpdeskly",
        description="A customer support agent for an online shop.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="log the tokens and the time of each request to Claude",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check that Helpdeskly is configured")
    ask_command = commands.add_parser("ask", help="answer one customer message")
    ask_command.add_argument("question", help="the customer's message")
    ask_command.add_argument(
        "--attach",
        action="append",
        default=[],
        type=Path,
        metavar="FILE",
        help=(
            "a file the customer sent: a PDF or a JPEG, PNG, GIF or WebP image. "
            "Repeat it to attach more files"
        ),
    )
    chat_command = commands.add_parser(
        "chat", help="hold a conversation with a customer"
    )
    chat_command.add_argument(
        "--resume",
        metavar="ID",
        help="go on with the conversation that has this id, where it was left",
    )
    web_command = commands.add_parser(
        "web", help="serve the chat page, where customers talk to Helpdeskly"
    )
    web_command.add_argument(
        "--host",
        default=WEB_HOST,
        help="the address to listen on (default: %(default)s, only this computer)",
    )
    web_command.add_argument(
        "--port",
        default=WEB_PORT,
        type=int,
        help="the port to listen on (default: %(default)s)",
    )
    web_command.add_argument(
        "--keep-serving",
        default=0,
        type=int,
        metavar="SECONDS",
        help=(
            "when told to stop, serve this much longer, until a load balancer "
            "notices (default: %(default)s)"
        ),
    )
    commands.add_parser(
        "migrate", help="create the tables of the database, or bring them up to date"
    )
    commands.add_parser("seed", help="load the test shop's orders")
    commands.add_parser(
        "pay-test-orders",
        help="pay for the test orders in Stripe's sandbox, as their customers did",
    )
    commands.add_parser("tickets", help="count the tickets filed so far")
    handoffs_command = commands.add_parser(
        "handoffs", help="list the questions that wait for a person of the team"
    )
    handoffs_command.add_argument(
        "--answered",
        type=int,
        metavar="ID",
        help="take this one off the list, once the customer has their answer",
    )
    costs_command = commands.add_parser(
        "costs", help="say what conversations cost and how long customers wait"
    )
    costs_command.add_argument(
        "--hours",
        type=int,
        metavar="N",
        help=(
            "count only the messages of the last N hours "
            f"(default: {KEEP_CONVERSATIONS_DAYS} days)"
        ),
    )
    commands.add_parser(
        "mcp", help="serve the shop's lookups to another assistant over MCP"
    )
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    try:
        return run(args, client, stripe_client)
    except psycopg.OperationalError as error:
        print(
            f"The database does not answer: {error}\n"
            "To start the one of this computer, run: "
            "docker compose up --detach --wait database",
            file=sys.stderr,
        )
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        print(
            "The tables of the database are missing or old. Run: helpdeskly migrate",
            file=sys.stderr,
        )
    return 1


def run(
    args: argparse.Namespace,
    client: anthropic.Anthropic | None,
    stripe_client: stripe.StripeClient | None,
) -> int:
    """Run the command that was asked for, and return its exit code."""
    if args.command == "ask":
        return ask(args.question, args.attach, client, stripe_client)
    if args.command == "chat":
        return chat(client, stripe_client, args.resume)
    if args.command == "web":
        return web(
            client, stripe_client, args.host, args.port, args.keep_serving
        )
    if args.command == "migrate":
        return migrate_database()
    if args.command == "seed":
        return seed()
    if args.command == "pay-test-orders":
        return pay_test_orders(stripe_client)
    if args.command == "tickets":
        return tickets()
    if args.command == "handoffs":
        return handoffs(args.answered)
    if args.command == "costs":
        return costs(args.hours)
    if args.command == "mcp":
        return mcp()
    return doctor()