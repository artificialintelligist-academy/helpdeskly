import asyncio
from contextlib import closing

from claude_agent_sdk.testing import run_session_store_conformance

from helpdeskly import storage
from helpdeskly.conversations import ConversationStore, forget_old_conversations

KEY = {"project_key": "-shop-claude-work", "session_id": "conversation-1"}


def test_the_store_keeps_the_agent_sdks_contract(tmp_path):
    databases = []

    def new_store():
        conn = storage.connect(tmp_path / f"conformance-{len(databases)}.db")
        databases.append(conn)
        return ConversationStore(conn)

    try:
        asyncio.run(run_session_store_conformance(new_store))
    finally:
        for conn in databases:
            conn.close()


def test_the_store_keeps_once_an_entry_the_sdk_sends_twice():
    entry = {"type": "user", "uuid": "entry-1", "text": "Where is my order 1042?"}
    with closing(storage.connect()) as conn:
        store = ConversationStore(conn)

        asyncio.run(store.append(KEY, [entry]))
        asyncio.run(store.append(KEY, [entry]))

        assert asyncio.run(store.load(KEY)) == [entry]


def test_conversations_untouched_for_30_days_are_forgotten():
    with closing(storage.connect()) as conn:
        store = ConversationStore(conn)
        for session_id, days in [("old", 31), ("recent", 29)]:
            key = {**KEY, "session_id": session_id}
            asyncio.run(store.append(key, [{"type": "user", "uuid": session_id}]))
            with conn:
                conn.execute(
                    "UPDATE conversation_entries SET stored_at = datetime('now', ?) "
                    "WHERE session_id = ?",
                    (f"-{days} days", session_id),
                )

        assert forget_old_conversations(conn) == 1
        assert asyncio.run(store.load({**KEY, "session_id": "old"})) is None
        assert asyncio.run(store.load({**KEY, "session_id": "recent"})) is not None