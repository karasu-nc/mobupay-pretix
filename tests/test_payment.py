import json
import pytest
import requests
from datetime import timedelta
from decimal import Decimal
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.test import RequestFactory
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Order, OrderPayment, OrderRefund
from pretix.base.payment import PaymentException

from pretix_mobupay import logic, sync

from .conftest import API, LIVE_KEY, TEST_KEY, opened, remote_payment

SESSIONS = API + "/api/v1/payments/sessions"
CHECKOUT = "https://pay.mobupay.nc/checkout?session=ses_1"


def session_body(payment_id="pay_1", url=CHECKOUT, **extra):
    body = {
        "paymentId": payment_id,
        "sessionId": "ses_" + payment_id,
        "checkoutUrl": url,
        "status": "pending",
        "expiresAt": (now() + timedelta(minutes=30)).isoformat(),
    }
    body.update(extra)
    return body


def make_request(event, iframe=False):
    request = RequestFactory().get("/")
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
    if iframe:
        request.session["iframe_session"] = True
    request.event = event
    request.organizer = event.organizer
    request.sales_channel = event.organizer.sales_channels.get(identifier="web")
    return request


def execute(provider, payment, iframe=False):
    with scopes_disabled():
        return provider.execute_payment(make_request(provider.event, iframe), payment)


def sent(api, index=0):
    call = api.calls[index]
    return call.request, json.loads(call.request.body) if call.request.body else None


# ── Ouverture de la session ────────────────────────────────────────────────


def test_execute_payment_opens_a_session(provider, payment, api):
    api.add("POST", SESSIONS, json=session_body())
    url = execute(provider, payment)
    assert url == CHECKOUT

    request, body = sent(api)
    assert request.headers["Authorization"] == "Bearer " + LIVE_KEY
    with scopes_disabled():
        fingerprint = payment.order.tagged_secret(
            "plugins:pretix_mobupay:idempotency", 12
        )
    assert request.headers["Idempotency-Key"] == "pretix-%s-%s-1" % (
        sync.external_id(payment),
        fingerprint,
    )
    assert request.headers["User-Agent"].startswith("Mobupay-pretix/")
    assert body["externalId"] == sync.external_id(payment)
    assert body["email"] == "client@example.nc"
    assert body["languageCode"] == "fr"
    assert body["notificationUrl"].endswith("/mobulia/concert/mobupay/webhook/")
    assert (
        "/mobulia/concert/mobupay/return/%s/" % payment.order.code
        in body["redirectUrl"]
    )
    assert body["redirectUrl"].endswith("/%s/" % payment.pk)
    assert "?" not in body["redirectUrl"]
    assert body["order"]["reference"] == payment.order.full_code
    assert body["order"]["amount"] == 13100
    assert body["order"]["currency"] == "XPF"
    assert len(body["order"]["items"]) == 3
    assert "invoicing" not in body["order"]
    assert "storeId" not in body

    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED
    info = payment.info_data
    assert info["paymentId"] == "pay_1"
    assert info["checkoutUrl"] == CHECKOUT
    assert info["attempt"] == 1
    assert info["testmode"] is False


def test_test_mode_order_uses_the_test_key(provider, make_order, api):
    order = make_order(testmode=True)
    with scopes_disabled():
        payment = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    request, _body = sent(api)
    assert request.headers["Authorization"] == "Bearer " + TEST_KEY
    payment.refresh_from_db()
    assert payment.info_data["testmode"] is True


def test_payment_page_language_follows_the_order(provider, make_order, api):
    order = make_order()
    with scopes_disabled():
        order.locale = "de-informal"
        order.save(update_fields=["locale"])
        payment = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    _request, body = sent(api)
    assert body["languageCode"] == "en"


def test_store_id_is_a_top_level_field(provider, payment, api, event):
    event.settings.set("payment_mobupay_store_id", "PAITA")
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    _request, body = sent(api)
    assert body["storeId"] == "PAITA"
    assert "storeId" not in body["order"]


def test_options_reduce_the_payload(provider, payment, api, event):
    event.settings.set("payment_mobupay_send_order_details", False)
    event.settings.set("payment_mobupay_send_customer_details", False)
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    _request, body = sent(api)
    assert set(body["order"]) == {"reference", "amount", "currency"}


def test_widget_breaks_out_of_the_iframe(provider, payment, api):
    api.add("POST", SESSIONS, json=session_body())
    url = execute(provider, payment, iframe=True)
    assert url.startswith("/redirect/?url=")
    assert "framebreak=true" in url


def test_session_error_fails_the_payment_quietly(provider, payment, api):
    api.add(
        "POST",
        SESSIONS,
        json={
            "message": "La requête est invalide.",
            "fields": [{"field": "order.amount", "message": "trop petit"}],
        },
        status=400,
    )
    with pytest.raises(PaymentException):
        execute(provider, payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED
    assert "order.amount : trop petit" in payment.info_data["error"]
    # Le client voit l'erreur a l'ecran : pas de courriel « paiement echoue » en plus.
    assert len(mail.outbox) == 0


def test_network_error_fails_the_payment(provider, payment, api):
    api.add("POST", SESSIONS, body=requests.exceptions.ConnectTimeout("timeout"))
    with pytest.raises(PaymentException):
        execute(provider, payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


def test_no_checkout_url_fails_the_payment(provider, payment, api):
    api.add("POST", SESSIONS, json={"paymentId": "pay_1"})
    with pytest.raises(PaymentException):
        execute(provider, payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


def test_missing_key_refuses_the_payment(provider, payment, event, api):
    event.settings.set("payment_mobupay_api_key_live", "")
    with pytest.raises(PaymentException):
        execute(provider, payment)
    assert len(api.calls) == 0


def test_key_of_the_other_environment_is_never_used(provider, payment, event, api):
    # Une cle de test posee hors du formulaire dans le champ de production.
    event.settings.set("payment_mobupay_api_key_live", TEST_KEY)
    with pytest.raises(PaymentException):
        execute(provider, payment)
    assert len(api.calls) == 0


# ── Facturation ─────────────────────────────────────────────────────────────


def test_invoicing_requested_when_mobupay_issues_invoices(
    provider, payment, api, event
):
    event.settings.set("payment_mobupay_invoicing", "yes_send")
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    _request, body = sent(api)
    assert body["order"]["invoicing"] == {
        "enabled": True,
        "operationType": "SERVICES",
        "send": True,
    }
    payment.refresh_from_db()
    assert payment.info_data["invoicing"] == "requested"


def test_no_invoicing_when_pretix_issues_invoices(provider, payment, api, event):
    event.settings.set("payment_mobupay_invoicing", "yes")
    event.settings.set("invoice_generate", "paid")
    api.add("POST", SESSIONS, json=session_body())
    execute(provider, payment)
    _request, body = sent(api)
    assert "invoicing" not in body["order"]
    payment.refresh_from_db()
    assert payment.info_data["invoicing"] == "pretix_invoicing_active"


def test_invoicing_refusal_never_blocks_the_payment(provider, payment, api, event):
    event.settings.set("payment_mobupay_invoicing", "yes")
    api.add(
        "POST",
        SESSIONS,
        json={"message": "Mentions manquantes", "code": "INVOICING_INCOMPLETE"},
        status=422,
    )
    api.add("POST", SESSIONS, json=session_body())
    assert execute(provider, payment) == CHECKOUT
    first, first_body = sent(api, 0)
    second, second_body = sent(api, 1)
    assert "invoicing" in first_body["order"]
    assert "invoicing" not in second_body["order"]
    assert (
        second.headers["Idempotency-Key"]
        == first.headers["Idempotency-Key"] + "-sans-facture"
    )
    payment.refresh_from_db()
    assert payment.info_data["invoicing"] == "refused"
    with scopes_disabled():
        assert (
            payment.order.all_logentries()
            .filter(action_type="pretix_mobupay.invoice_not_requested")
            .exists()
        )


# ── Reprise d'une session deja ouverte ──────────────────────────────────────


def test_resume_reuses_a_live_session(provider, payment, api):
    opened(payment, expiresAt=(now() + timedelta(minutes=20)).isoformat())
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="pending"),
    )
    assert execute(provider, payment) == CHECKOUT
    assert [c.request.method for c in api.calls] == ["GET"]


def test_resume_opens_a_new_session_when_the_previous_one_expired(
    provider, payment, api
):
    opened(payment)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="expired"),
    )
    api.add(
        "POST",
        SESSIONS,
        json=session_body("pay_2", "https://pay.mobupay.nc/checkout?session=ses_2"),
    )
    url = execute(provider, payment)
    assert url.endswith("ses_2")
    request, _body = sent(api, 1)
    assert request.headers["Idempotency-Key"].endswith("-2")
    payment.refresh_from_db()
    assert payment.info_data["paymentId"] == "pay_2"
    assert payment.info_data["attempt"] == 2
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED


def test_resume_opens_a_new_session_when_the_known_one_is_past_its_expiry(
    provider, payment, api
):
    opened(payment, expiresAt=(now() - timedelta(minutes=1)).isoformat())
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="pending"),
    )
    api.add("POST", SESSIONS, json=session_body("pay_2"))
    execute(provider, payment)
    assert [c.request.method for c in api.calls] == ["GET", "POST"]


def test_resume_confirms_an_already_paid_session(provider, payment, api):
    opened(payment)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="captured"),
    )
    assert execute(provider, payment) is None
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.STATUS_PAID


def test_resume_keeps_the_known_session_when_mobupay_is_unreachable(
    provider, payment, api
):
    opened(payment)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        body=requests.exceptions.ConnectTimeout("t"),
    )
    assert execute(provider, payment) == CHECKOUT
    assert len(api.calls) == 1


# ── Disponibilite et affichage ──────────────────────────────────────────────


def test_is_allowed(provider, event):
    with scopes_disabled():
        assert provider.is_allowed(make_request(event), Decimal("100"))
        event.settings.set("payment_mobupay_api_key_live", "")
        provider = event.get_payment_providers()["mobupay"]
        assert not provider.is_allowed(make_request(event), Decimal("100"))
        # En mode test, c'est la cle de test qui compte.
        event.testmode = True
        event.save()
        assert provider.is_allowed(make_request(event), Decimal("100"))


def test_not_offered_in_another_currency(provider, event):
    with scopes_disabled():
        event.currency = "USD"
        event.save()
        assert not provider.is_allowed(make_request(event), Decimal("100"))


def test_order_change_allowed_follows_the_order_mode(provider, make_order, event):
    event.settings.set("payment_mobupay_api_key_test", "")
    live_order = make_order()
    test_order = make_order(testmode=True)
    with scopes_disabled():
        assert provider.order_change_allowed(live_order)
        assert not provider.order_change_allowed(test_order)


def test_test_mode_message(provider, event):
    assert provider.test_mode_message
    event.settings.set("payment_mobupay_api_key_test", "")
    assert provider.test_mode_message is None


def test_public_name(event):
    from django.utils import translation
    from i18nfield.strings import LazyI18nString

    with scopes_disabled(), translation.override("fr"):
        assert event.get_payment_providers()["mobupay"].public_name == "Carte bancaire"
    event.settings.set(
        "payment_mobupay_public_name", LazyI18nString({"fr": "Carte (Mobupay)"})
    )
    with scopes_disabled(), translation.override("fr"):
        assert event.get_payment_providers()["mobupay"].public_name == "Carte (Mobupay)"


def test_control_and_api_details(provider, payment):
    opened(payment, status="captured")
    with scopes_disabled():
        html = provider.payment_control_render(None, payment)
        assert "pay_1" in html
        assert provider.payment_control_render_short(payment) == "pay_1"
        assert provider.matching_id(payment) == "pay_1"
        assert provider.api_payment_details(payment) == {
            "payment_id": "pay_1",
            "status": "captured",
            "testmode": False,
        }


def test_shred_keeps_only_references(provider, payment):
    opened(payment, error="Carte refusée pour Jeanne Wayenece")
    with scopes_disabled():
        provider.shred_payment_info(payment)
    payment.refresh_from_db()
    assert payment.info_data == {
        "paymentId": "pay_1",
        "status": "pending",
        "testmode": False,
        "attempt": 1,
        "_shredded": True,
    }


# ── Remboursement ───────────────────────────────────────────────────────────


@pytest.fixture
def paid_payment(payment):
    opened(payment, status="captured")
    with scopes_disabled():
        payment.confirm()
    payment.refresh_from_db()
    return payment


def make_refund(payment, amount):
    with scopes_disabled():
        return payment.order.refunds.create(
            payment=payment,
            source=OrderRefund.REFUND_SOURCE_ADMIN,
            state=OrderRefund.REFUND_STATE_CREATED,
            amount=amount,
            provider="mobupay",
        )


def test_partial_refund(provider, paid_payment, api):
    assert provider.payment_refund_supported(paid_payment)
    assert provider.payment_partial_refund_supported(paid_payment)
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={
            "id": "re_1",
            "status": "completed",
            "originalAmount": 2500,
            "originalCurrency": "XPF",
        },
    )
    refund = make_refund(paid_payment, Decimal("2500"))
    with scopes_disabled():
        provider.execute_refund(refund)
    request, body = sent(api)
    # `amountCents`, dans la devise d'origine : des francs pour le XPF.
    assert body == {"amountCents": 2500, "reason": "pretix %s" % refund.full_id}
    assert request.headers["Idempotency-Key"].startswith("pretix-refund-")
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert refund.info_data["refundId"] == "re_1"
    with scopes_disabled():
        assert provider.refund_matching_id(refund) == "re_1"


def test_refund_comment_goes_to_the_audit_log(provider, paid_payment, api):
    api.add("POST", API + "/api/v1/payments/pay_1/refund", json={"id": "re_1"})
    refund = make_refund(paid_payment, Decimal("13100"))
    refund.comment = "Concert annulé"
    refund.save()
    with scopes_disabled():
        provider.execute_refund(refund)
    _request, body = sent(api)
    assert body["reason"] == "pretix %s : Concert annulé" % refund.full_id


def test_refused_refund(provider, paid_payment, api):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={"message": "Montant supérieur au solde remboursable."},
        status=400,
    )
    refund = make_refund(paid_payment, Decimal("20000"))
    with scopes_disabled(), pytest.raises(PaymentException, match="solde"):
        provider.execute_refund(refund)
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_CREATED  # pretix le passe en echec
    assert "solde" in refund.info_data["error"]


def test_refund_without_mobupay_reference(provider, payment):
    with scopes_disabled():
        payment.confirm()
    assert not provider.payment_refund_supported(payment)
    with scopes_disabled(), pytest.raises(PaymentException):
        provider.execute_refund(make_refund(payment, Decimal("100")))


def test_idempotency_key_differs_between_instances(make_order):
    # Deux commandes de meme code dans deux instances n'ont pas le meme secret.
    first, second = make_order(), make_order()
    with scopes_disabled():
        fp1 = first.tagged_secret("plugins:pretix_mobupay:idempotency", 12)
        fp2 = second.tagged_secret("plugins:pretix_mobupay:idempotency", 12)
    assert fp1 != fp2
    assert logic.idempotency_key("G", fp1, 1) != logic.idempotency_key("G", fp2, 1)


def test_resume_when_pretix_is_busy_shows_a_message(provider, payment, api):
    from pretix.base.services.locking import LockTimeoutException
    from unittest import mock

    opened(payment)
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="captured"),
    )
    from django.utils import translation

    with (
        translation.override("en"),
        mock.patch.object(OrderPayment, "confirm", side_effect=LockTimeoutException()),
        pytest.raises(PaymentException, match="busy"),
    ):
        execute(provider, payment)


def test_deferred_refund_stays_in_transit(provider, paid_payment, api):
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={"id": "re_2", "status": "processing"},
    )
    refund = make_refund(paid_payment, Decimal("1000"))
    with scopes_disabled():
        provider.execute_refund(refund)
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_TRANSIT
    assert refund.info_data["refundId"] == "re_2"


@pytest.mark.parametrize(
    "state,expected",
    [
        ("pending", "being confirmed"),
        ("failed", "no amount was charged"),
        ("created", "not completed your payment"),
    ],
)
def test_pending_text_tells_what_really_happened(provider, payment, state, expected):
    from django.utils import translation

    with scopes_disabled():
        payment.state = state
        payment.save(update_fields=["state"])
        with translation.override("en"):
            html = provider.payment_pending_render(None, payment)
    assert expected in html


def test_refund_with_the_real_api_response(provider, paid_payment, api):
    # Reponse reelle de l'environnement de test (recette du 2026-10-20).
    api.add(
        "POST",
        API + "/api/v1/payments/pay_1/refund",
        json={
            "id": "ref_4ha4rv445or6ymh7",
            "status": "completed",
            "originalAmount": 1000,
            "originalCurrency": "XPF",
        },
        status=201,
    )
    refund = make_refund(paid_payment, Decimal("1000"))
    with scopes_disabled():
        provider.execute_refund(refund)
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert refund.info_data["refundId"] == "ref_4ha4rv445or6ymh7"
