import requests
from datetime import timedelta
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Order, OrderPayment

from pretix_mobupay import sync

from .conftest import API, opened, remote_payment


def age(payment, minutes):
    with scopes_disabled():
        OrderPayment.objects.filter(pk=payment.pk).update(
            created=now() - timedelta(minutes=minutes)
        )


def test_catches_up_a_payment_whose_webhook_was_lost(payment, api):
    opened(payment)
    age(payment, 10)
    api.add("GET", API + "/api/v1/payments/pay_1", json=remote_payment(payment))
    assert sync.poll_pending() == 1
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.STATUS_PAID


def test_leaves_the_webhook_time_to_arrive(payment, api):
    opened(payment)
    age(payment, 1)
    assert sync.poll_pending() == 0
    assert len(api.calls) == 0


def test_does_not_go_back_forever(payment, api):
    opened(payment)
    age(payment, 8 * 24 * 60)
    assert sync.poll_pending() == 0


def test_ignores_payments_without_a_session(payment, api):
    age(payment, 10)
    assert sync.poll_pending() == 0


def test_ignores_payments_of_events_without_the_plugin(payment, event, api):
    opened(payment)
    age(payment, 10)
    with scopes_disabled():
        event.disable_plugin("pretix_mobupay")
        event.save()
    assert sync.poll_pending() == 0
    assert len(api.calls) == 0


def test_one_failure_does_not_stop_the_others(make_order, api):
    first, second = make_order(), make_order()
    payments = []
    for index, order in enumerate((first, second), start=1):
        with scopes_disabled():
            payment = order.payments.create(
                provider="mobupay", state="created", amount=order.total
            )
        opened(payment, payment_id="pay_%d" % index)
        age(payment, 10 + index)
        payments.append(payment)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_2",
        body=requests.exceptions.ConnectTimeout("t"),
    )
    api.add(
        "GET", API + "/api/v1/payments/pay_1", json=remote_payment(payments[0], "pay_1")
    )
    assert sync.poll_pending() == 1
    payments[0].refresh_from_db()
    assert payments[0].state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_still_waiting_keeps_the_payment_open(payment, api):
    opened(payment)
    age(payment, 10)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="pending"),
    )
    assert sync.poll_pending() == 1
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED


def test_periodic_signal_runs_the_catch_up(payment, api):
    from pretix.base.signals import periodic_task

    opened(payment)
    age(payment, 10)
    api.add("GET", API + "/api/v1/payments/pay_1", json=remote_payment(payment))
    periodic_task.send_robust(None)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
