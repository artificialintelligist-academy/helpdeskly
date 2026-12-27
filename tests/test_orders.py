from datetime import date

from helpdeskly.orders import Order, OrderLine, OrderStatus, ReturnStatus, Shipment

LINES = (OrderLine("Ethiopia coffee beans 500 g", 1, 1590),)
ADDRESS = "Calle de Alcalá 120, 28009 Madrid"


def delivered_order(delivered_on):
    return Order(
        number=1043,
        email="lucia.martin@example.com",
        placed_on=date(2026, 11, 20),
        status=OrderStatus.DELIVERED,
        delivery_address=ADDRESS,
        lines=LINES,
        shipment=Shipment(
            "Northline Express",
            "NLX0381774",
            shipped_on=date(2026, 11, 21),
            delivered_on=delivered_on,
        ),
    )


def test_an_order_can_be_returned_up_to_30_days_after_delivery():
    order = delivered_order(date(2026, 11, 24))

    assert order.return_by == date(2026, 12, 24)
    assert order.return_status(date(2026, 12, 24)) == ReturnStatus.OPEN


def test_an_order_cannot_be_returned_the_day_after_the_last_day():
    order = delivered_order(date(2026, 11, 24))

    assert order.return_status(date(2026, 12, 25)) == ReturnStatus.CLOSED


def test_a_christmas_present_can_be_returned_until_15_january():
    order = delivered_order(date(2026, 12, 10))

    assert order.return_by == date(2027, 1, 15)


def test_an_order_on_its_way_has_no_last_day_to_return_it():
    order = Order(
        number=1042,
        email="lucia.martin@example.com",
        placed_on=date(2026, 12, 8),
        status=OrderStatus.SHIPPED,
        delivery_address=ADDRESS,
        lines=LINES,
        shipment=Shipment("Northline Express", "NLX0428193", date(2026, 12, 9)),
    )

    assert order.return_by is None
    assert order.return_status(date(2026, 12, 13)) == ReturnStatus.NOT_DELIVERED


def test_a_cancelled_order_has_nothing_to_return():
    order = Order(
        number=1045,
        email="marco.rossi@example.com",
        placed_on=date(2026, 12, 1),
        status=OrderStatus.CANCELLED,
        delivery_address=ADDRESS,
        lines=LINES,
    )

    assert order.return_status(date(2026, 12, 13)) == ReturnStatus.CANCELLED


def test_only_an_order_still_being_prepared_can_go_to_another_address():
    orders = {
        status: Order(
            number=1044,
            email="marco.rossi@example.com",
            placed_on=date(2026, 12, 11),
            status=status,
            delivery_address=ADDRESS,
            lines=LINES,
        )
        for status in OrderStatus
    }

    assert {
        status: order.can_change_delivery_address for status, order in orders.items()
    } == {
        OrderStatus.PROCESSING: True,
        OrderStatus.SHIPPED: False,
        OrderStatus.DELIVERED: False,
        OrderStatus.CANCELLED: False,
    }


def test_only_a_cancelled_order_can_be_refunded():
    orders = {
        status: Order(
            number=1045,
            email="marco.rossi@example.com",
            placed_on=date(2026, 12, 1),
            status=status,
            delivery_address=ADDRESS,
            lines=LINES,
        )
        for status in OrderStatus
    }

    assert {status: order.can_be_refunded for status, order in orders.items()} == {
        OrderStatus.PROCESSING: False,
        OrderStatus.SHIPPED: False,
        OrderStatus.DELIVERED: False,
        OrderStatus.CANCELLED: True,
    }