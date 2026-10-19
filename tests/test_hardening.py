"""Non-regression des constats de la relecture independante du 2026-10-20.

Chaque test rejoue un scenario d'attaque ou de panne qui faisait defaut avant
correction.
"""

import json
import pytest
import requests
import time
from datetime import timedelta
from decimal import Decimal
from django.contrib.messages import get_messages
from django.utils import translation
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Order, OrderPayment, OrderRefund, Team, User
from pretix.base.services.locking import LockTimeoutException
from unittest import mock

from pretix_mobupay import payment as payment_module, sync
from pretix_mobupay.client import sign

from .conftest import (
    API,
    LIVE_KEY,
    LIVE_SECRET,
    TEST_KEY,
    opened,
    post_webhook,
    remote_payment,
)
from .test_payment import execute, make_refund, session_body
from .test_webhook import event_body, logs, refund_body

SECRET_URL = API + "/api/v1/webhooks/signing-secret"
PAYMENT_URL = API + "/api/v1/payments/pay_1"
PREFIX = "payment_mobupay_"


@pytest.fixture
def admin(client, organizer, event):
    with scopes_disabled():
        user = User.objects.create_user("admin@example.nc", "motdepasse-de-test")
        team = Team.objects.create(
            organizer=organizer,
            name="Admins",
            all_events=True,
            all_event_permissions=True,
        )
        team.members.add(user)
    client.force_login(user)
    return user


def settings_form(**overrides):
    data = {
        PREFIX + "_enabled": "on",
        PREFIX + "api_key_live": "*****",
        PREFIX + "api_key_test": "*****",
        PREFIX + "invoicing": "no",
        PREFIX + "operation_type": "SERVICES",
        PREFIX + "_restrict_to_sales_channels": "web",
    }
    data.update({PREFIX + k: v for k, v in overrides.items()})
    return data


# ── 1. Base de l'API et secret de signature ─────────────────────────────────


def test_api_base_is_not_an_event_setting(provider):
    with scopes_disabled():
        assert "api_base" not in provider.settings_form_fields


def test_api_base_comes_from_the_instance_configuration(monkeypatch):
    assert payment_module.configured_api_base() == "https://api.mobupay.nc"
    monkeypatch.setenv("PRETIX_MOBUPAY_API_BASE", "https://recette.mobupay.nc")
    assert payment_module.configured_api_base() == "https://recette.mobupay.nc"


def test_stored_keys_never_leave_for_a_submitted_url(client, admin, event, api):
    api.add("GET", SECRET_URL, json={"webhookSecret": LIVE_SECRET})
    response = client.post(
        "/control/event/mobulia/concert/settings/payment/mobupay",
        settings_form(api_base="https://evil.example"),
    )
    assert response.status_code == 302
    assert api.calls, "la verification doit avoir eu lieu"
    assert all(c.request.url.startswith(API + "/") for c in api.calls)


def test_rejected_form_cannot_plant_a_signing_secret(
    client, admin, event, payment, api
):
    """Une cle d'un autre compte, verifiee pendant un formulaire REJETE, ne doit laisser
    aucun secret utilisable : sinon de faux webhooks marqueraient des commandes payees.
    """

    def answer(request):
        auth = request.headers["Authorization"]
        if auth == "Bearer sk_live_compte_de_l_attaquant":
            return (200, {}, '{"webhookSecret": "whsec_attaquant"}')
        if auth == "Bearer " + LIVE_KEY:
            return (200, {}, json.dumps({"webhookSecret": LIVE_SECRET}))
        return (401, {}, '{"message": "Clé refusée"}')

    api.add_callback("GET", SECRET_URL, callback=answer)
    response = client.post(
        "/control/event/mobulia/concert/settings/payment/mobupay",
        settings_form(api_key_live="sk_live_compte_de_l_attaquant"),
    )
    # La cle de test (stockee) est refusee : le formulaire est rejete.
    assert response.status_code == 200
    event.settings.flush()
    assert event.settings.get(PREFIX + "api_key_live") == LIVE_KEY
    with scopes_disabled():
        provider = event.get_payment_providers()["mobupay"]
        assert provider.signing_secret(False) == LIVE_SECRET
    opened(payment)
    forged = post_webhook(client, event, event_body(payment), "whsec_attaquant")
    assert forged.status_code in (403, 503)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED


def test_check_result_of_an_unsaved_key_is_not_shown(provider, event, api):
    api.add("GET", SECRET_URL, json={"webhookSecret": "whsec_autre"})
    with scopes_disabled():
        provider.check_key(False, key="sk_live_jamais_enregistree")
        assert provider.stored_check(False) is None
        assert provider.signing_secret(False) == LIVE_SECRET


# ── 2. Paiements clos cote pretix, page Mobupay encore payable ──────────────


def test_canceled_payment_paid_in_an_old_tab_is_recorded_on_return(
    client, provider, payment, api
):
    # Le client a relance le paiement : pretix a annule P-1, sa page reste ouverte.
    opened(payment, expiresAt=(now() + timedelta(minutes=20)).isoformat())
    with scopes_disabled():
        payment.state = OrderPayment.PAYMENT_STATE_CANCELED
        payment.save(update_fields=["state"])
        url = provider.return_url(payment).replace("http://example.com", "")
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="captured"))
    response = client.get(url + "?status=success&paymentId=pay_1")
    assert response["Location"].endswith("?paid=yes")
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def _age(payment, minutes):
    with scopes_disabled():
        OrderPayment.objects.filter(pk=payment.pk).update(
            created=now() - timedelta(minutes=minutes)
        )


def test_periodic_catch_up_reads_canceled_payments_while_payable(make_order, api):
    payable, expired, ended = [], [], []
    for bucket, extra in (
        (payable, {"expiresAt": (now() + timedelta(minutes=10)).isoformat()}),
        (expired, {"expiresAt": (now() - timedelta(hours=2)).isoformat()}),
        (ended, {"status": "expired"}),
    ):
        order = make_order()
        with scopes_disabled():
            p = order.payments.create(
                provider="mobupay",
                state=OrderPayment.PAYMENT_STATE_CANCELED,
                amount=order.total,
            )
        opened(p, payment_id="pay_%s" % p.pk, **extra)
        _age(p, 10)
        bucket.append(p)
    target = payable[0]
    api.add(
        "GET",
        API + "/api/v1/payments/pay_%s" % target.pk,
        json=remote_payment(target, "pay_%s" % target.pk),
    )
    assert sync.poll_pending() == 1
    assert [c.request.url for c in api.calls] == [
        API + "/api/v1/payments/pay_%s" % target.pk
    ]
    target.refresh_from_db()
    assert target.state == OrderPayment.PAYMENT_STATE_CONFIRMED


# ── 3. Course : une nouvelle session pendant que l'ancienne est reglee ──────


def test_new_session_never_overwrites_a_payment_confirmed_meanwhile(
    provider, payment, api
):
    opened(payment, expiresAt=(now() - timedelta(minutes=5)).isoformat())
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="pending"))

    def confirmed_meanwhile(request):
        # Le webhook de l'ancienne session confirme le paiement pendant l'appel.
        with scopes_disabled():
            OrderPayment.objects.filter(pk=payment.pk).update(
                state=OrderPayment.PAYMENT_STATE_CONFIRMED
            )
        return (201, {}, json.dumps(session_body("pay_2")))

    api.add_callback(
        "POST", API + "/api/v1/payments/sessions", callback=confirmed_meanwhile
    )
    assert execute(provider, payment) is None
    payment.refresh_from_db()
    assert payment.info_data["paymentId"] == "pay_1"


# ── 4. Requetes forgees qui provoquaient une erreur 500 ────────────────────


def test_non_ascii_signature_is_a_wrong_signature(client, event, payment, api):
    opened(payment)
    api.add("GET", SECRET_URL, json={"webhookSecret": LIVE_SECRET})
    raw = json.dumps(event_body(payment)).encode()
    response = client.post(
        "/mobulia/concert/mobupay/webhook/",
        data=raw,
        content_type="application/json",
        headers={
            "X-Mobupay-Timestamp": str(int(time.time())),
            "X-Mobupay-Signature-V2": "é" * 64,
        },
    )
    assert response.status_code == 403


def test_deeply_nested_json_is_refused(client, event):
    raw = b"[" * 50000 + b"]" * 50000
    response = client.post(
        "/mobulia/concert/mobupay/webhook/",
        data=raw,
        content_type="application/json",
        headers=sign(raw, LIVE_SECRET),
    )
    assert response.status_code == 403


def test_absurd_payment_number_is_ignored(client, event, payment):
    body = event_body(payment)
    body["data"]["externalId"] = "MOBULIA-CONCERT-ABCDE-P-" + "9" * 5000
    assert post_webhook(client, event, body).status_code == 200


# ── 5. Rotation du secret : un vrai webhook n'est jamais perdu ──────────────


def test_unknown_payment_never_triggers_a_secret_refetch(client, event, payment, api):
    body = event_body(payment)
    body["data"]["externalId"] = "AUTRE-EVENEMENT-ZZZZZ-P-1"
    assert post_webhook(client, event, body, secret="whsec_faux").status_code == 403
    assert len(api.calls) == 0


# ── 6. Remboursements : issue incertaine, statut inconnu ────────────────────


@pytest.fixture
def paid_payment(payment):
    opened(payment, status="captured")
    with scopes_disabled():
        payment.confirm()
    payment.refresh_from_db()
    return payment


def test_refund_timeout_is_left_to_do_not_failed(provider, paid_payment, api):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        body=requests.exceptions.ReadTimeout("t"),
    )
    refund = make_refund(paid_payment, Decimal("2500"))
    with scopes_disabled():
        provider.execute_refund(
            refund
        )  # pas d'exception : pretix ne le marque pas echoue
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_CREATED
    assert refund.info_data["uncertain"] is True


def test_refund_server_error_is_left_to_do(provider, paid_payment, api):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={"message": "Erreur interne"},
        status=502,
    )
    refund = make_refund(paid_payment, Decimal("2500"))
    with scopes_disabled():
        provider.execute_refund(refund)
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_CREATED


def test_uncertain_refund_is_concluded_by_its_webhook(
    client, event, provider, paid_payment, api
):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        body=requests.exceptions.ReadTimeout("t"),
    )
    refund = make_refund(paid_payment, Decimal("5000"))
    with scopes_disabled():
        provider.execute_refund(refund)
    # Le remboursement avait bien eu lieu : Mobupay le notifie.
    body = refund_body(paid_payment, refund_id="ref_reel", amount=5000)
    assert post_webhook(client, event, body).status_code == 200
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert refund.info_data["refundId"] == "ref_reel"
    with scopes_disabled():
        assert paid_payment.refunds.count() == 1


def test_unknown_refund_status_decides_nothing(provider, paid_payment, api):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={"id": "ref_x", "status": "statut_inconnu"},
        status=201,
    )
    refund = make_refund(paid_payment, Decimal("1000"))
    with scopes_disabled():
        provider.execute_refund(refund)
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_TRANSIT


# ── 7. Paiements encaisses puis rembourses, relus par la reprise ────────────


def test_partially_refunded_payment_is_confirmed_by_the_catch_up(payment, api):
    opened(payment)
    _age(payment, 10)
    api.add(
        "GET", PAYMENT_URL, json=remote_payment(payment, status="partially_refunded")
    )
    sync.poll_pending()
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_fully_refunded_payment_is_closed_not_confirmed(payment, api):
    opened(payment)
    _age(payment, 10)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="refunded"))
    sync.poll_pending()
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CANCELED
    assert logs(payment.order, "pretix_mobupay.refunded_before_confirmation")
    # Il n'est plus relu ensuite.
    assert sync.poll_pending() == 0


# ── 8. Reprise d'une session avec pretix occupe ─────────────────────────────


def test_busy_pretix_on_resume_makes_the_customer_wait(provider, payment, api):
    from pretix.base.payment import PaymentException

    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="captured"))
    with (
        mock.patch.object(OrderPayment, "confirm", side_effect=LockTimeoutException()),
        pytest.raises(PaymentException),
    ):
        execute(provider, payment)
    payment.refresh_from_db()
    # Pas de bouton « payer a nouveau » : le paiement patiente.
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING


# ── 9. Reprise periodique bornee et tournante ───────────────────────────────


def test_catch_up_stops_when_mobupay_is_down_and_rotates(make_order, api):
    payments = []
    for index in range(4):
        order = make_order()
        with scopes_disabled():
            p = order.payments.create(
                provider="mobupay", state="created", amount=order.total
            )
        opened(p, payment_id="pay_%d" % index)
        _age(p, 10 + index)
        payments.append(p)
        api.add(
            "GET",
            API + "/api/v1/payments/pay_%d" % index,
            body=requests.exceptions.ConnectTimeout("t"),
        )
    sync.poll_pending()
    # Arret apres trois echecs reseau d'affilee.
    first_run = [c.request.url for c in api.calls]
    assert len(first_run) == 3
    sync.poll_pending()
    # Le paiement oublie au premier passage passe en tete du suivant.
    second_run = [c.request.url for c in api.calls][3:]
    assert second_run[0] not in first_run


def test_periodic_task_dispatches_the_catch_up(payment, api):
    from pretix.base.signals import periodic_task

    opened(payment)
    _age(payment, 10)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment))
    with mock.patch(
        "pretix_mobupay.tasks.poll_pending_payments.apply_async",
        wraps=lambda *a, **k: None,
    ) as dispatched:
        periodic_task.send_robust(None)
    assert dispatched.called


# ── 10. Textes : dire ce qui s'est vraiment passe ───────────────────────────


def test_unconfirmable_order_message_does_not_claim_sold_out(
    client, provider, payment, event, api
):
    opened(payment)
    with scopes_disabled():
        order = payment.order
        order.status = Order.STATUS_EXPIRED
        order.expires = now() - timedelta(days=1)
        order.save()
        for quota in event.quotas.all():
            quota.size = 0
            quota.save()
        url = provider.return_url(payment).replace("http://example.com", "")
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="captured"))
    with translation.override("en"):
        response = client.get(url)
    texts = " ".join(str(m) for m in get_messages(response.wsgi_request))
    assert "could not be confirmed automatically" in texts or "validée" in texts


def test_invoicing_refusal_reason_is_kept(provider, payment, api, event):
    event.settings.set(PREFIX + "invoicing", "yes")
    api.add(
        "POST",
        API + "/api/v1/payments/sessions",
        json={"message": "SIRET du marchand manquant", "code": "BILLING_SETTINGS"},
        status=422,
    )
    api.add("POST", API + "/api/v1/payments/sessions", json=session_body())
    execute(provider, payment)
    payment.refresh_from_db()
    assert payment.info_data["invoicingError"] == "SIRET du marchand manquant"
    entry = logs(payment.order, "pretix_mobupay.invoice_not_requested")[0]
    with translation.override("en"):
        assert "SIRET du marchand manquant" in str(entry.display())
        assert "incomplete" not in str(entry.display())


def test_test_key_still_used_for_test_orders(provider, make_order, api):
    # Garde-fou inchange apres la refonte des secrets.
    order = make_order(testmode=True)
    with scopes_disabled():
        p = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    api.add("POST", API + "/api/v1/payments/sessions", json=session_body())
    execute(provider, p)
    assert api.calls[0].request.headers["Authorization"] == "Bearer " + TEST_KEY
