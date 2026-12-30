import asyncio
import threading
from contextlib import ExitStack

from claude_agent_sdk.testing import run_session_store_conformance

from evals.databases import new_database
from helpdeskly import storage
from helpdeskly.conversations import (
    ConversationState,
    ConversationStore,
    add_email,
    forget_old_conversations,
    save_state,
)
from helpdeskly.handoffs import hand_off, mark_answered, open_handoffs

KEY = {"project_key": "-shop-claude-work", "session_id": "conversation-1"}


def test_the_store_keeps_the_agent_sdks_contract():
    with ExitStack() as contracts:

        def new_store():
            url = contracts.enter_context(new_database())
            db = contracts.enter_context(storage.open_database(url))
            return ConversationStore(db, project=None)

        asyncio.run(run_session_store_conformance(new_store))


def test_the_store_keeps_once_an_entry_the_sdk_sends_twice():
    entry = {"type": "user", "uuid": "entry-1", "text": "Where is my order 1042?"}
    with storage.open_database() as db:
        store = ConversationStore(db)

        asyncio.run(store.append(KEY, [entry]))
        asyncio.run(store.append(KEY, [entry]))

        assert asyncio.run(store.load(KEY)) == [entry]


def test_the_store_keeps_any_character():
    # A tool can return it, and PostgreSQL refuses it in most of its types.
    entry = {"type": "user", "uuid": "entry-1", "text": "\0 ☕ \ud83d"}
    with storage.open_database() as db:
        store = ConversationStore(db)

        asyncio.run(store.append(KEY, [entry]))

        assert asyncio.run(store.load(KEY)) == [entry]


def test_the_page_goes_on_while_a_conversation_is_saved():
    with storage.open_database() as db:
        store = ConversationStore(db)

        async def save_behind_a_lock():
            with db.connection() as conn:
                conn.execute("LOCK TABLE conversation_entries")
                saving = asyncio.create_task(store.append(KEY, [{"type": "user"}]))
                await asyncio.sleep(0.2)
                assert not saving.done()
            await saving

        asyncio.run(save_behind_a_lock())

        assert asyncio.run(store.load(KEY)) == [{"type": "user"}]


def test_conversations_untouched_for_30_days_are_forgotten():
    kept_in = (
        "conversation_entries",
        "conversation_states",
        "conversation_emails",
        "web_messages",
        "web_tickets",
        "handoffs",
    )
    dated = ("conversation_entries", "conversation_emails", "web_messages")
    with storage.open_database() as db:
        store = ConversationStore(db)
        for session_id, days in [("old", 31), ("recent", 29)]:
            key = {**KEY, "session_id": session_id}
            asyncio.run(store.append(key, [{"type": "user", "uuid": session_id}]))
            save_state(db, session_id, ConversationState(1200, policy_sent=True))
            add_email(db, session_id, "lucia.martin@example.com", limit=3)
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO web_messages (session_id, question) VALUES (%s, 'Hi')",
                    (session_id,),
                )
                conn.execute(
                    "INSERT INTO web_tickets (session_id, last_message_id) "
                    "VALUES (%s, 1)",
                    (session_id,),
                )
                conn.execute(
                    "INSERT INTO handoffs (session_id, reply_to, summary, answered_at) "
                    "VALUES (%s, 'lucia.martin@example.com', 'Hi', now() + %s::interval)",
                    (session_id, f"-{days} days"),
                )
                for table in dated:
                    conn.execute(
                        f"UPDATE {table} SET stored_at = now() + %s::interval "
                        "WHERE session_id = %s",
                        (f"-{days} days", session_id),
                    )

        assert forget_old_conversations(db) == 1

        with db.connection() as conn:
            for table in kept_in:
                rows = conn.execute(f"SELECT session_id FROM {table}").fetchall()
                assert [row["session_id"] for row in rows] == ["recent"], table


def test_a_message_that_comes_while_old_conversations_are_deleted_is_kept():
    with storage.open_database() as db:
        asyncio.run(ConversationStore(db).append(KEY, [{"type": "user", "uuid": "1"}]))
        with db.connection() as conn:
            conn.execute(
                "UPDATE conversation_entries SET stored_at = now() - interval '31 days'"
            )
        forgetting = threading.Thread(target=forget_old_conversations, args=[db])
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO web_messages (session_id, question) "
                "VALUES ('conversation-1', 'I am back')"
            )
            forgetting.start()
            forgetting.join(timeout=0.5)
        forgetting.join()

        assert asyncio.run(ConversationStore(db).load(KEY)) is not None


def test_a_conversation_a_customer_comes_back_to_is_kept_whole():
    with storage.open_database() as db:
        store = ConversationStore(db)
        add_email(db, "conversation-1", "lucia.martin@example.com", limit=3)
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO web_messages (session_id, question) "
                "VALUES ('conversation-1', 'Hi')"
            )
            for table in ("conversation_emails", "web_messages"):
                conn.execute(
                    f"UPDATE {table} SET stored_at = now() - interval '31 days'"
                )
        asyncio.run(store.append(KEY, [{"type": "user", "uuid": "today"}]))

        assert forget_old_conversations(db) == 0

        with db.connection() as conn:
            for table in ("conversation_emails", "web_messages"):
                rows = conn.execute(f"SELECT session_id FROM {table}").fetchall()
                assert len(rows) == 1, table


def test_a_conversation_that_waits_for_the_team_is_kept_until_it_is_answered():
    with storage.open_database() as db:
        asyncio.run(
            ConversationStore(db).append(KEY, [{"type": "user", "uuid": "entry-1"}])
        )
        hand_off(db, KEY["session_id"], "marco.rossi@example.com", None, "Decaf?")
        with db.connection() as conn:
            conn.execute(
                "UPDATE conversation_entries SET stored_at = now() - interval '31 days'"
            )

        assert forget_old_conversations(db) == 0

        [handoff] = open_handoffs(db)
        mark_answered(db, handoff.id)
        with db.connection() as conn:
            conn.execute("UPDATE handoffs SET answered_at = now() - interval '31 days'")

        assert forget_old_conversations(db) == 1