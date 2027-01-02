"""The first tables: orders, tickets, conversations, handoffs and measures.

A migration does not change once it has run in a shop: to change a table, add
another one. So the values of each status are written here and not imported.
This file says how the tables were on their first day.
"""

from alembic import op

revision = "0001"
down_revision = None

TABLES = """
CREATE TABLE orders (
    number BIGINT PRIMARY KEY,
    email TEXT NOT NULL,
    placed_on DATE NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    delivery_address TEXT NOT NULL CHECK (delivery_address != ''),
    payment_id TEXT UNIQUE,
    approval_request_id TEXT UNIQUE
);

CREATE TABLE order_lines (
    order_number BIGINT NOT NULL REFERENCES orders (number),
    position INTEGER NOT NULL,
    product TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    PRIMARY KEY (order_number, position)
);

CREATE TABLE shipments (
    order_number BIGINT PRIMARY KEY REFERENCES orders (number),
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    shipped_on DATE NOT NULL,
    delivered_on DATE CHECK (delivered_on >= shipped_on)
);

CREATE TABLE tickets (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    question TEXT NOT NULL,
    reply TEXT NOT NULL,
    category TEXT NOT NULL
        CHECK (category IN ('order', 'shipping', 'return', 'other')),
    language TEXT NOT NULL,
    needs_person BOOLEAN NOT NULL,
    summary TEXT NOT NULL
);

CREATE TABLE ticket_orders (
    ticket_id BIGINT NOT NULL REFERENCES tickets (id),
    order_number BIGINT NOT NULL,
    PRIMARY KEY (ticket_id, order_number)
);

CREATE TABLE failed_lookups (
    order_number BIGINT NOT NULL,
    email TEXT NOT NULL,
    failed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (order_number, email)
);

-- JSON and not JSONB, which refuses a text with the character NUL.
CREATE TABLE conversation_entries (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_key TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subpath TEXT NOT NULL,
    uuid TEXT,
    entry JSON NOT NULL,
    stored_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, project_key, subpath, uuid)
);

CREATE TABLE conversation_states (
    session_id TEXT PRIMARY KEY,
    context_tokens INTEGER NOT NULL,
    policy_sent BOOLEAN NOT NULL
);

CREATE TABLE conversation_emails (
    session_id TEXT NOT NULL,
    email TEXT NOT NULL,
    stored_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, email)
);

CREATE TABLE web_messages (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id TEXT NOT NULL,
    question TEXT NOT NULL,
    reply TEXT,
    stored_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- The page asks for the messages of one conversation all the time.
CREATE INDEX web_messages_of_a_conversation ON web_messages (session_id);

CREATE TABLE unanswered_messages (
    message_id BIGINT PRIMARY KEY REFERENCES web_messages (id) ON DELETE CASCADE,
    last_entry_id BIGINT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE reply_measures (
    message_id BIGINT PRIMARY KEY REFERENCES web_messages (id) ON DELETE CASCADE,
    microdollars BIGINT NOT NULL,
    first_text_seconds DOUBLE PRECISION,
    seconds DOUBLE PRECISION NOT NULL
);

CREATE TABLE web_tickets (
    session_id TEXT PRIMARY KEY,
    last_message_id BIGINT NOT NULL
);

CREATE TABLE handoffs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id TEXT NOT NULL,
    reply_to TEXT NOT NULL,
    order_number BIGINT,
    summary TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    answered_at TIMESTAMPTZ
);
"""


def upgrade() -> None:
    op.execute(TABLES)