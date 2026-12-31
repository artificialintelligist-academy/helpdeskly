"""One line of messages for every copy of the page: which ones somebody is answering."""

from alembic import op

revision = "0002"
down_revision = "0001"

CHANGES = """
-- Until when a copy of the page has the message. NULL is that nobody has it.
ALTER TABLE unanswered_messages ADD COLUMN held_until TIMESTAMPTZ;

-- One message of each conversation at a time, whichever copies they reach. If one
-- has more, only the last waits: the page asks to send the others again.
ALTER TABLE unanswered_messages ADD COLUMN session_id TEXT;
UPDATE unanswered_messages SET session_id = web_messages.session_id
    FROM web_messages WHERE id = message_id;
DELETE FROM unanswered_messages WHERE message_id NOT IN
    (SELECT MAX(message_id) FROM unanswered_messages GROUP BY session_id);
ALTER TABLE unanswered_messages ADD UNIQUE (session_id);
ALTER TABLE unanswered_messages ALTER COLUMN session_id SET NOT NULL;
"""


def upgrade() -> None:
    op.execute(CHANGES)