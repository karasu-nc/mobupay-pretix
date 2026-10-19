import pytest
import requests
from datetime import timedelta
from decimal import Decimal
from django.core import mail
from django.utils import translation
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Order, OrderPayment, OrderRefund
from pretix.base.services.locking import LockTimeoutException
from unittest import mock

from pretix_mobupay import sync

from .conftest import (
    API,
    LIVE_SECRET,
    TEST_SECRET,
    opened,
    post_webhook,
    webhook_url,
)

SECRET_URL = API + "/api/v1/webhooks/signing-secret"


def event_body(payment, type_="payment.captured", event_id="evt_1", **data):
    body = {
        "paymentId": "pay_1",
        "externalId": sync.external_id(payment),
        "status": type_.split(".", 1)[1],
        "amount": 10978,
        "currency": "EUR",
        "grossAmount": int(payment.amount),
        "originalCurrency": "XPF",
        "order": {"reference": payment.order.full_code},
    }
    body.update(data)
    return {"id": event_id, "type": type_, "createdAt": now().isoformat(), "data": body}


def logs(order, action_type):
    with scopes_disabled():
        return list(order.all_logentries().filter(action_type=action_type))


@pytest.fixture
def open_payment(payment):
    return opened(payment)


def test_captured_marks_the_order_paid(client, event, open_payment):
    response = post_webhook(client, event, event_body(open_payment))
    assert response.status_code == 200
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert open_payment.info_data["status"] == "captured"
    open_payment.order.refresh_from_db()
    assert open_payment.order.status == Order.STATUS_PAID
    entries = logs(open_payment.order, "pretix_mobupay.event")
    assert len(entries) == 1
    assert entries[0].parsed_data["result"] == "confirmed"
    with translation.override("en"):
        assert entries[0].display() == "Mobupay notification: payment captured."
    with translation.override("fr"):
        assert entries[0].display() == "Notification Mobupay : paiement encaissé."


@pytest.mark.parametrize("status", ["authorized", "transit"])
def test_authorized_and_transit_are_paid_too(client, event, open_payment, status):
    body = event_body(open_payment, "payment." + status)
    assert post_webhook(client, event, body).status_code == 200
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_replayed_event_is_applied_once(client, event, open_payment):
    body = event_body(open_payment)
    assert post_webhook(client, event, body).status_code == 200
    assert post_webhook(client, event, body).status_code == 200
    assert len(logs(open_payment.order, "pretix_mobupay.event")) == 1
    open_payment.refresh_from_db()
    assert open_payment.info_data["events"] == ["evt_1"]


def test_invalid_signature_is_refused(client, event, open_payment, api):
    # Le secret est redemande une fois (il a pu tourner) : c'est bien le meme, la
    # signature est fausse.
    api.add("GET", SECRET_URL, json={"webhookSecret": LIVE_SECRET})
    response = post_webhook(
        client, event, event_body(open_payment), secret="whsec_faux"
    )
    assert response.status_code == 403
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CREATED


def test_unverifiable_signature_is_replayed_later(client, event, open_payment, api):
    # Mobupay injoignable au moment de redemander le secret : on ne sait pas si la
    # signature est fausse ou le secret change. 503 : le vrai webhook sera rejoue.
    api.add("GET", SECRET_URL, body=requests.exceptions.ConnectTimeout("t"))
    response = post_webhook(
        client, event, event_body(open_payment), secret="whsec_faux"
    )
    assert response.status_code == 503


def test_unsigned_request_is_refused_without_calling_mobupay(
    client, event, open_payment, api
):
    response = post_webhook(client, event, event_body(open_payment), secret=None)
    assert response.status_code == 403
    assert len(api.calls) == 0


def test_get_is_not_allowed(client, event):
    assert client.get(webhook_url(event)).status_code == 405


def test_test_mode_order_is_verified_with_the_test_secret(
    client, event, make_order, api
):
    order = make_order(testmode=True)
    with scopes_disabled():
        payment = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    opened(payment)
    api.add("GET", SECRET_URL, json={"webhookSecret": TEST_SECRET})
    # Signe avec le secret de PRODUCTION : refuse pour une commande de test.
    assert (
        post_webhook(client, event, event_body(payment), LIVE_SECRET).status_code == 403
    )
    assert (
        post_webhook(client, event, event_body(payment), TEST_SECRET).status_code == 200
    )
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_unknown_payment_is_acknowledged(client, event, open_payment):
    body = event_body(open_payment)
    body["data"]["externalId"] = "AUTRE-EVENEMENT-ZZZZZ-P-1"
    assert post_webhook(client, event, body).status_code == 200
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CREATED


def test_unknown_payment_with_a_forged_signature_is_refused(
    client, event, open_payment
):
    body = event_body(open_payment)
    body["data"]["externalId"] = "AUTRE-EVENEMENT-ZZZZZ-P-1"
    assert post_webhook(client, event, body, secret="whsec_faux").status_code == 403


def test_failed_payment(client, event, open_payment):
    assert (
        post_webhook(
            client, event, event_body(open_payment, "payment.failed")
        ).status_code
        == 200
    )
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_FAILED
    # pretix previent le client et lui propose de payer a nouveau.
    assert len(mail.outbox) == 1


@pytest.mark.parametrize("type_", ["payment.expired", "payment.cancelled"])
def test_abandoned_payment_is_canceled(client, event, open_payment, type_):
    assert (
        post_webhook(client, event, event_body(open_payment, type_)).status_code == 200
    )
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CANCELED
    assert logs(open_payment.order, "pretix.event.order.payment.canceled")


def test_event_of_a_previous_session_decides_nothing(client, event, payment):
    opened(payment, payment_id="pay_2")
    body = event_body(payment, "payment.expired", paymentId="pay_1")
    assert post_webhook(client, event, body).status_code == 200
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED
    assert payment.info_data["paymentId"] == "pay_2"


def test_previous_session_paid_after_all_is_adopted(client, event, payment):
    opened(payment, payment_id="pay_2")
    body = event_body(payment, "payment.captured", paymentId="pay_1")
    assert post_webhook(client, event, body).status_code == 200
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert payment.info_data["paymentId"] == "pay_1"


def test_second_payment_is_recorded_for_refund(client, event, open_payment):
    assert post_webhook(client, event, event_body(open_payment)).status_code == 200
    body = event_body(open_payment, event_id="evt_2", paymentId="pay_2")
    assert post_webhook(client, event, body).status_code == 200
    with scopes_disabled():
        payments = list(open_payment.order.payments.order_by("local_id"))
    assert len(payments) == 2
    second = payments[1]
    assert second.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert second.amount == open_payment.amount
    assert second.info_data["paymentId"] == "pay_2"
    assert second.info_data["secondOf"] == open_payment.full_id
    assert logs(open_payment.order, "pretix_mobupay.second_payment")
    # Rejoue : rien de plus.
    assert post_webhook(client, event, dict(body, id="evt_3")).status_code == 200
    with scopes_disabled():
        assert open_payment.order.payments.count() == 2


def test_amount_mismatch_is_not_confirmed(client, event, open_payment):
    body = event_body(open_payment, grossAmount=100)
    assert post_webhook(client, event, body).status_code == 200
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CREATED
    assert logs(open_payment.order, "pretix_mobupay.amount_mismatch")


def test_missing_original_amount_skips_the_check(client, event, open_payment):
    body = event_body(open_payment)
    del body["data"]["grossAmount"]
    del body["data"]["originalCurrency"]
    assert post_webhook(client, event, body).status_code == 200
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_payment_after_expiry_with_sold_out_quota(client, event, open_payment, items):
    with scopes_disabled():
        order = open_payment.order
        order.status = Order.STATUS_EXPIRED
        order.expires = now() - timedelta(days=1)
        order.save()
        for quota in event.quotas.all():
            quota.size = 0
            quota.save()
    assert post_webhook(client, event, event_body(open_payment)).status_code == 200
    open_payment.refresh_from_db()
    # L'argent est encaisse : le paiement est enregistre, l'organisateur decide.
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    order.refresh_from_db()
    assert order.status == Order.STATUS_EXPIRED


def test_busy_pretix_asks_mobupay_to_retry(client, event, open_payment):
    with mock.patch.object(OrderPayment, "confirm", side_effect=LockTimeoutException()):
        response = post_webhook(client, event, event_body(open_payment))
    assert response.status_code == 503
    # Rien n'est retenu : la nouvelle livraison sera appliquee.
    open_payment.refresh_from_db()
    assert "events" not in open_payment.info_data


def test_our_own_failure_asks_mobupay_to_retry(client, event, open_payment):
    with mock.patch.object(OrderPayment, "confirm", side_effect=RuntimeError("bug")):
        response = post_webhook(client, event, event_body(open_payment))
    assert response.status_code == 500


# ── Secret de signature ─────────────────────────────────────────────────────


def test_rotated_secret_is_fetched_again(client, event, open_payment, api):
    event.settings.set("payment_mobupay_webhook_secret_live", "whsec_ancien")
    api.add(
        "GET",
        API + "/api/v1/webhooks/signing-secret",
        json={"webhookSecret": LIVE_SECRET},
    )
    assert post_webhook(client, event, event_body(open_payment)).status_code == 200
    event.settings.flush()
    assert event.settings.get("payment_mobupay_webhook_secret_live") == LIVE_SECRET


def test_missing_secret_asks_mobupay_to_retry(client, event, open_payment, api):
    event.settings.delete("payment_mobupay_webhook_secret_live")
    api.add(
        "GET",
        API + "/api/v1/webhooks/signing-secret",
        body=requests.exceptions.ConnectTimeout("t"),
    )
    assert post_webhook(client, event, event_body(open_payment)).status_code == 503


# ── Remboursements faits hors de pretix ─────────────────────────────────────


@pytest.fixture
def paid_payment(client, event, open_payment):
    assert post_webhook(client, event, event_body(open_payment)).status_code == 200
    open_payment.refresh_from_db()
    return open_payment


def refund_body(
    payment,
    refund_id="re_9",
    amount=5000,
    event_id="evt_r1",
    type_="payment.partially_refunded",
):
    return event_body(
        payment,
        type_,
        event_id=event_id,
        status="captured",
        refundId=refund_id,
        refundOriginalAmount=amount,
        amount=4190,
    )


def test_refund_made_in_the_merchant_area_appears_in_pretix(
    client, event, paid_payment
):
    assert post_webhook(client, event, refund_body(paid_payment)).status_code == 200
    with scopes_disabled():
        refunds = list(paid_payment.refunds.all())
    assert len(refunds) == 1
    refund = refunds[0]
    assert refund.state == OrderRefund.REFUND_STATE_EXTERNAL
    assert refund.source == OrderRefund.REFUND_SOURCE_EXTERNAL
    assert refund.amount == Decimal("5000.00")
    assert refund.info_data == {
        "refundId": "re_9",
        "source": "mobupay",
        "status": "captured",
    }
    # Une seconde livraison du meme remboursement n'en cree pas un second.
    assert (
        post_webhook(
            client, event, refund_body(paid_payment, event_id="evt_r2")
        ).status_code
        == 200
    )
    with scopes_disabled():
        assert paid_payment.refunds.count() == 1


def test_refund_made_from_pretix_is_not_counted_twice(client, event, paid_payment):
    with scopes_disabled():
        paid_payment.order.refunds.create(
            payment=paid_payment,
            source=OrderRefund.REFUND_SOURCE_ADMIN,
            state=OrderRefund.REFUND_STATE_DONE,
            amount=Decimal("5000"),
            provider="mobupay",
            info='{"refundId": "re_9"}',
        )
    assert post_webhook(client, event, refund_body(paid_payment)).status_code == 200
    with scopes_disabled():
        assert paid_payment.refunds.count() == 1


def test_refund_without_original_amount_creates_nothing(client, event, paid_payment):
    body = refund_body(paid_payment)
    del body["data"]["refundOriginalAmount"]
    assert post_webhook(client, event, body).status_code == 200
    with scopes_disabled():
        assert paid_payment.refunds.count() == 0


def test_refund_before_the_capture_is_replayed_until_the_capture_arrives(
    client, event, open_payment
):
    # Le remboursement arrive avant la capture (webhook de capture en retard). Acquitte,
    # il serait perdu : 503, Mobupay le rejouera.
    body = refund_body(open_payment, refund_id="re_tot")
    assert post_webhook(client, event, body).status_code == 503
    with scopes_disabled():
        assert open_payment.refunds.count() == 0
    open_payment.refresh_from_db()
    assert "events" not in open_payment.info_data
    # La capture arrive, puis le remboursement est rejoue : tout est reflete.
    assert post_webhook(client, event, event_body(open_payment)).status_code == 200
    assert post_webhook(client, event, body).status_code == 200
    with scopes_disabled():
        assert open_payment.refunds.get().amount == Decimal("5000.00")


def test_refund_of_a_second_payment_targets_it(client, event, paid_payment):
    body = event_body(paid_payment, event_id="evt_2", paymentId="pay_2")
    assert post_webhook(client, event, body).status_code == 200
    body = refund_body(paid_payment, amount=13100, type_="payment.refunded")
    body["data"]["paymentId"] = "pay_2"
    assert post_webhook(client, event, body).status_code == 200
    with scopes_disabled():
        second = paid_payment.order.payments.get(local_id=2)
        assert second.refunds.count() == 1
        assert paid_payment.refunds.count() == 0


def test_deferred_refund_from_pretix_is_completed_by_the_webhook(
    client, event, paid_payment
):
    with scopes_disabled():
        refund = paid_payment.order.refunds.create(
            payment=paid_payment,
            source=OrderRefund.REFUND_SOURCE_ADMIN,
            state=OrderRefund.REFUND_STATE_TRANSIT,
            amount=Decimal("5000"),
            provider="mobupay",
            info='{"refundId": "re_9", "status": "processing"}',
        )
    assert post_webhook(client, event, refund_body(paid_payment)).status_code == 200
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    with scopes_disabled():
        assert paid_payment.refunds.count() == 1


def test_forged_requests_cannot_make_us_hammer_mobupay(
    client, event, open_payment, api
):
    # pretix sans Redis a un cache factice : la garde doit tenir sans lui.
    api.add(
        "GET",
        API + "/api/v1/webhooks/signing-secret",
        json={"webhookSecret": LIVE_SECRET},
    )
    codes = []
    for event_id in ("evt_f1", "evt_f2", "evt_f3"):
        body = event_body(open_payment, event_id=event_id)
        codes.append(post_webhook(client, event, body, secret="whsec_faux").status_code)
    # Un seul appel sortant ; ensuite, la garde fait repondre « plus tard » (sans effet
    # pour une requete forgee, et sans perte pour un vrai webhook).
    assert codes == [403, 503, 503]
    assert len(api.calls) == 1
    open_payment.refresh_from_db()
    assert open_payment.state == OrderPayment.PAYMENT_STATE_CREATED
