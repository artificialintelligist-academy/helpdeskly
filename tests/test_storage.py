from dataclasses import replace
from datetime import date

import psycopg
import pytest

from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.orders import (
    OrderLine,
    OrderStatus,
    Shipment,
    add_orders,
    change_delivery_address,
    count_orders,
    find_order,
    get_order,
)
from helpdeskly.shop.seed import TEST_ORDERS
from helpdeskly.shop.tickets import Category, Ticket, add_ticket, count_tickets


def test_seed_adds_the_test_orders(capsys):
    exit_code = main(["seed"])

    assert exit_code == 0
    assert capsys.readouterr().out == "Added 5 test orders.\n"
    with storage.open_database() as db:
        assert count_orders(db) == 5


def test_seed_does_nothing_when_there_are_orders(capsys):
    main(["seed"])
    capsys.readouterr()

    exit_code = main(["seed"])

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "The database already has orders, nothing to add.\n"
    )
    with storage.open_database() as db:
        assert count_orders(db) == 5


def test_get_order_returns_its_lines_in_order_and_its_total():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        order = get_order(conn, 1042)

    assert order is not None
    assert order.email == "lucia.martin@example.com"
    assert order.placed_on == date(2026, 12, 8)
    assert order.status == OrderStatus.SHIPPED
    assert order.lines == (
        OrderLine("Colombia coffee beans 250 g", 2, 890),
        OrderLine("Manual coffee grinder", 1, 3450),
    )
    assert order.total_cents == 5230


def test_get_order_returns_its_shipment():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        order = get_order(conn, 1043)

    assert order is not None
    assert order.shipment == Shipment(
        "Northline Express",
        "NLX0381774",
        shipped_on=date(2026, 11, 21),
        delivered_on=date(2026, 11, 24),
    )


def test_get_order_returns_none_for_an_unknown_number():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 9999) is None


def test_find_order_returns_the_order_when_the_email_matches():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        order = find_order(conn, 1042, "lucia.martin@example.com")

    assert order is not None
    assert order.number == 1042


def test_find_order_ignores_case_and_spaces_in_the_email():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        order = find_order(conn, 1042, "  Lucia.Martin@Example.com ")

    assert order is not None
    assert order.number == 1042


def test_find_order_hides_an_order_placed_with_another_email():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        assert find_order(conn, 1042, "marco.rossi@example.com") is None


def test_the_database_of_this_computer_is_the_default(monkeypatch):
    monkeypatch.delenv("HELPDESKLY_DATABASE_URL")
    monkeypatch.delenv("HELPDESKLY_READER_URL")

    place = "only-for-this-computer@127.0.0.1:5432/helpdeskly"
    assert storage.database_url() == f"postgresql://helpdeskly:{place}"
    assert storage.reader_url() == f"postgresql://helpdeskly_reader:{place}"


def test_the_reader_reads_and_cannot_change_anything():
    main(["seed"])

    with storage.open_database(storage.reader_url()) as db:
        with db.connection() as conn:
            assert get_order(conn, 1044).number == 1044
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            change_delivery_address(db, 1044, "Calle Mayor 5, 28013 Madrid")


def test_the_shops_user_cannot_run_programs_next_to_the_database():
    with (
        storage.open_database() as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        db.connection() as conn,
    ):
        conn.execute("COPY orders FROM PROGRAM 'id'")


def test_a_command_says_how_to_start_the_database(monkeypatch, capsys):
    monkeypatch.setenv(
        "HELPDESKLY_DATABASE_URL", "postgresql://helpdeskly@127.0.0.1:1/helpdeskly"
    )

    exit_code = main(["tickets"])

    assert exit_code == 1
    assert "docker compose up --detach --wait database" in (
        capsys.readouterr().err
    )


def test_the_database_can_restart_while_a_program_uses_it():
    with storage.open_database() as db:
        with db.connection() as conn:
            alive = conn.info.backend_pid
        # What happens to every connection when PostgreSQL stops.
        with psycopg.connect(storage.database_url()) as other:
            other.execute("SELECT pg_terminate_backend(%s)", (alive,))

        assert count_orders(db) == 0


def test_a_connection_does_not_wait_for_a_computer_that_is_gone():
    # Without these, the system waits for minutes, and the whole page with it.
    with storage.open_database() as db, db.connection() as conn:
        settings = conn.info.get_parameters()

    assert settings["tcp_user_timeout"] == "5000"
    assert settings["keepalives_idle"] == "5"


def test_the_database_does_not_wait_for_a_program_that_is_gone():
    with storage.open_database() as db, db.connection() as conn:
        [timeout] = (
            conn.execute("SHOW idle_in_transaction_session_timeout").fetchone().values()
        )

    assert timeout == "5s"


@pytest.mark.parametrize("status", OrderStatus)
def test_the_database_takes_every_status_of_an_order(status):
    order = replace(TEST_ORDERS[2], status=status)

    with storage.open_database() as db:
        add_orders(db, [order])
        with db.connection() as conn:
            assert get_order(conn, order.number) == order


@pytest.mark.parametrize("category", Category)
def test_the_database_takes_every_category_of_a_ticket(category):
    ticket = Ticket(
        category=category,
        language="en",
        order_numbers=[],
        needs_person=False,
        summary="Asked something.",
    )

    with storage.open_database() as db:
        add_ticket(db, "Do you ship to Portugal?", "Yes.", ticket)

        assert count_tickets(db)[category] == 1