"""What any copy of the page needs to show a reply that another one writes."""

from alembic import op

revision = "0003"
down_revision = "0002"

CHANGES = """
-- What happens in each reply while it is written. It goes away with the message
-- that waits for the reply, once the whole reply is saved.
CREATE TABLE reply_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id BIGINT NOT NULL
        REFERENCES unanswered_messages (message_id) ON DELETE CASCADE,
    event TEXT NOT NULL,
    data JSON NOT NULL
);
CREATE INDEX reply_events_of_a_message ON reply_events (message_id, id);

-- The changes that wait for a customer. confirmed is NULL until they decide.
CREATE TABLE confirmations (
    id TEXT PRIMARY KEY,
    message_id BIGINT NOT NULL
        REFERENCES unanswered_messages (message_id) ON DELETE CASCADE,
    confirmed BOOLEAN
);
CREATE INDEX confirmations_of_a_message ON confirmations (message_id);
"""


def upgrade() -> None:
    op.execute(CHANGES)