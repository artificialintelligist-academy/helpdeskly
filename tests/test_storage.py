import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.orders import OrderLine, OrderStatus, Shipment


def test_seed_adds_the_test_orders(database, capsys):
    exit_code = main(["seed"])

    assert exit_code == 0
    assert capsys.readouterr().out == f"Added 5 test orders to {database}.\n"
    with closing(storage.connect()) as conn:
        assert storage.count_orders(conn) == 5


def test_seed_does_nothing_when_there_are_orders(database, capsys):
    main(["seed"])
    capsys.readouterr()

    exit_code = main(["seed"])

    assert exit_code == 0
    assert capsys.readouterr().out == (
        f"{database} already has orders, nothing to add.\n"
    )
    with closing(storage.connect()) as conn:
        assert storage.count_orders(conn) == 5


def test_get_order_returns_its_lines_in_order_and_its_total():
    main(["seed"])

    with closing(storage.connect()) as conn:
        order = storage.get_order(conn, 1042)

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

    with closing(storage.connect()) as conn:
        order = storage.get_order(conn, 1043)

    assert order is not None
    assert order.shipment == Shipment(
        "Northline Express",
        "NLX0381774",
        shipped_on=date(2026, 11, 21),
        delivered_on=date(2026, 11, 24),
    )


def test_get_order_returns_none_for_an_unknown_number():
    main(["seed"])

    with closing(storage.connect()) as conn:
        assert storage.get_order(conn, 9999) is None


def test_find_order_returns_the_order_when_the_email_matches():
    main(["seed"])

    with closing(storage.connect()) as conn:
        order = storage.find_order(conn, 1042, "lucia.martin@example.com")

    assert order is not None
    assert order.number == 1042


def test_find_order_ignores_case_and_spaces_in_the_email():
    main(["seed"])

    with closing(storage.connect()) as conn:
        order = storage.find_order(conn, 1042, "  Lucia.Martin@Example.com ")

    assert order is not None
    assert order.number == 1042


def test_find_order_hides_an_order_placed_with_another_email():
    main(["seed"])

    with closing(storage.connect()) as conn:
        assert storage.find_order(conn, 1042, "marco.rossi@example.com") is None


def test_the_database_lives_in_the_home_folder_by_default(monkeypatch):
    monkeypatch.delenv("HELPDESKLY_DB")

    assert storage.db_path() == Path.home() / ".helpdeskly" / "helpdeskly.db"


def test_a_read_only_connection_reads_and_cannot_change_anything():
    main(["seed"])

    with closing(storage.connect_read_only()) as conn:
        assert storage.get_order(conn, 1044).number == 1044
        with pytest.raises(sqlite3.OperationalError, match="readonly database"):
            storage.change_delivery_address(conn, 1044, "Calle Mayor 5, 28013 Madrid")