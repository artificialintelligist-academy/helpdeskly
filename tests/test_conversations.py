import asyncio
from contextlib import closing

from claude_agent_sdk.testing import run_session_store_conformance

from helpdeskly import storage
from helpdeskly.conversations import (
    ConversationState,
    ConversationStore,
    add_email,
    forget_old_conversations,
    save_state,
)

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
    kept_in = (
        "conversation_entries",
        "conversation_states",
        "conversation_emails",
        "web_messages",
    )
    with closing(storage.connect()) as conn:
        store = ConversationStore(conn)
        for session_id, days in [("old", 31), ("recent", 29)]:
            key = {**KEY, "session_id": session_id}
            asyncio.run(store.append(key, [{"type": "user", "uuid": session_id}]))
            save_state(conn, session_id, ConversationState(1200, policy_sent=True))
            add_email(conn, session_id, "lucia.martin@example.com", limit=3)
            with conn:
                conn.execute(
                    "INSERT INTO web_messages (session_id, question) VALUES (?, 'Hi')",
                    (session_id,),
                )
                for table in kept_in:
                    if table != "conversation_states":
                        conn.execute(
                            f"UPDATE {table} SET stored_at = datetime('now', ?) "
                            "WHERE session_id = ?",
                            (f"-{days} days", session_id),
                        )

        assert forget_old_conversations(conn) == 1

        for table in kept_in:
            rows = conn.execute(f"SELECT session_id FROM {table}").fetchall()
            assert [row["session_id"] for row in rows] == ["recent"], table


def test_a_conversation_a_customer_comes_back_to_is_kept_whole():
    with closing(storage.connect()) as conn:
        store = ConversationStore(conn)
        add_email(conn, "conversation-1", "lucia.martin@example.com", limit=3)
        with conn:
            conn.execute(
                "INSERT INTO web_messages (session_id, question) "
                "VALUES ('conversation-1', 'Hi')"
            )
            for table in ("conversation_emails", "web_messages"):
                conn.execute(
                    f"UPDATE {table} SET stored_at = datetime('now', '-31 days')"
                )
        asyncio.run(store.append(KEY, [{"type": "user", "uuid": "today"}]))

        assert forget_old_conversations(conn) == 0

        for table in ("conversation_emails", "web_messages"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1