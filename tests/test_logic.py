import pytest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pretix_mobupay import logic


@pytest.mark.parametrize(
    "status,expected",
    [
        ("captured", "done"),
        ("authorized", "done"),
        # Encaisse, fonds en route vers le marchand : c'est un paiement abouti.
        ("transit", "done"),
        ("succeeded", "done"),
        ("CAPTURED", "done"),
        ("pending", "waiting"),
        ("processing", "processing"),
        ("cancelled", "cancel"),
        ("canceled", "cancel"),
        ("expired", "cancel"),
        ("failed", "error"),
        ("refused", "error"),
        ("declined", "error"),
        ("refunded", "refund"),
        ("partially_refunded", "refund"),
        ("something_new", None),
        ("", None),
        (None, None),
    ],
)
def test_transition(status, expected):
    assert logic.transition(status) == expected


def test_status_falls_back_on_event_type():
    assert logic.status_of({}, "payment.expired") == "expired"
    assert logic.status_of({"status": "captured"}, "payment.expired") == "captured"
    assert logic.status_of({}, "other.thing") == ""


def test_refund_event_stays_a_refund_whatever_its_status():
    data = {"status": "captured", "refundId": "re_1"}
    assert logic.transition_for(data, "payment.partially_refunded") == "refund"
    assert logic.transition_for(data, "payment.captured") == "done"


def test_from_minor_units():
    assert logic.from_minor_units(11655, "XPF") == Decimal("11655.00")
    assert logic.from_minor_units("1199", "EUR") == Decimal("11.99")
    assert logic.from_minor_units(None, "EUR") is None
    assert logic.from_minor_units("abc", "EUR") is None


def test_amount_matches_uses_original_amount_never_internal_cents():
    # `amount` est en centimes EUR internes, meme pour un paiement en XPF.
    data = {
        "amount": 9767,
        "currency": "EUR",
        "grossAmount": 11655,
        "originalCurrency": "XPF",
    }
    assert logic.amount_matches(data, Decimal("11655.00"), "XPF") is True
    assert logic.amount_matches(data, Decimal("11000.00"), "XPF") is False
    assert logic.amount_matches(data, Decimal("11655.00"), "EUR") is False


def test_amount_check_skipped_without_original_amount():
    assert logic.amount_matches({"amount": 100}, Decimal("1.00"), "EUR") is None
    assert (
        logic.amount_matches({"grossAmount": "x", "originalCurrency": "EUR"}, 1, "EUR")
        is None
    )


def test_payment_to_data_xpf():
    data = logic.payment_to_data(
        {
            "id": "pay_1",
            "status": "captured",
            "originalAmount": "11655",
            "amountCents": 9767,
            "originalCurrency": "XPF",
        },
        "ORG-EV-ABC12-P-1",
    )
    assert data == {
        "externalId": "ORG-EV-ABC12-P-1",
        "status": "captured",
        "paymentId": "pay_1",
        "grossAmount": 11655,
        "originalCurrency": "XPF",
    }


def test_payment_to_data_eur_without_original_amount():
    data = logic.payment_to_data(
        {"id": "pay_2", "status": "pending", "amountCents": 2500, "currency": "EUR"}
    )
    assert data["grossAmount"] == 2500
    assert data["originalCurrency"] == "EUR"


def test_refund_of():
    assert logic.refund_of(
        {"refundId": "re_1", "refundOriginalAmount": 555, "originalCurrency": "xpf"}
    ) == {"refund_id": "re_1", "amount_minor": 555, "currency": "XPF"}
    # Sans montant d'origine, on ne cree rien.
    assert logic.refund_of({"refundId": "re_1", "amount": 465}) is None
    assert (
        logic.refund_of({"refundOriginalAmount": 555, "originalCurrency": "XPF"})
        is None
    )


def test_keys_and_environments():
    assert logic.key_environment("sk_live_abc") == "live"
    assert logic.key_environment(" sk_test_abc ") == "test"
    assert logic.key_environment("pk_live_abc") is None
    assert logic.key_matches_mode("sk_test_abc", testmode=True)
    assert not logic.key_matches_mode("sk_test_abc", testmode=False)
    assert not logic.key_matches_mode("sk_live_abc", testmode=True)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("", "missing"),
        ("http://localhost:8000/org/ev/mobupay/webhook/", "local"),
        ("http://127.0.0.1/x", "local"),
        ("http://[::1]:8000/x", "local"),
        ("https://pretix.local/x", "local"),
        ("http://billetterie.nc/x", "not_https"),
        ("https://billetterie.nc/org/ev/mobupay/webhook/", None),
    ],
)
def test_base_url_problem(url, expected):
    assert logic.base_url_problem(url) == expected


def test_session_expired():
    moment = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    assert logic.session_expired("2026-10-20T11:59:00Z", now=moment)
    assert logic.session_expired("2026-10-20T12:00:30Z", now=moment)  # dans la minute
    assert not logic.session_expired(
        (moment + timedelta(minutes=30)).isoformat(), now=moment
    )
    assert not logic.session_expired("", now=moment)
    assert not logic.session_expired("pas une date", now=moment)


def test_idempotency_key():
    key = logic.idempotency_key("ORG-EV-ABC12-P-1", "a1b2c3", 2)
    assert key == "pretix-ORG-EV-ABC12-P-1-a1b2c3-2"
    assert logic.idempotency_key("G", "f", 1, "-sans-facture").endswith(
        "-1-sans-facture"
    )


@pytest.mark.parametrize(
    "locale,expected",
    [
        ("fr", "fr"),
        ("FR", "fr"),
        ("fr_CA", "fr"),
        ("en", "en"),
        # Un code inconnu du prestataire de carte ferait echouer la session : toute
        # autre langue part en anglais.
        ("de-informal", "en"),
        ("zh-hans", "en"),
        ("", None),
        (None, None),
    ],
)
def test_page_language(locale, expected):
    assert logic.page_language(locale) == expected


def test_invoicing_disabled_by_default():
    assert logic.invoicing_request("no", "SERVICES", "False", False) == (None, None)


def test_invoicing_requested():
    request, reason = logic.invoicing_request("yes_send", "goods", "False", False)
    assert request == {"enabled": True, "operationType": "GOODS", "send": True}
    assert reason is None
    request, _reason = logic.invoicing_request("yes", "nonsense", "admin", False)
    assert request == {"enabled": True, "operationType": "SERVICES"}


@pytest.mark.parametrize("invoice_generate", ["True", "paid", "user", "user_paid"])
def test_never_two_invoices_when_pretix_invoices(invoice_generate):
    assert logic.pretix_invoicing_conflict(invoice_generate)
    assert logic.invoicing_request("yes", "SERVICES", invoice_generate, False) == (
        None,
        "pretix_invoicing_active",
    )


def test_never_two_invoices_for_an_invoiced_order():
    assert logic.invoicing_request("yes", "SERVICES", "admin", True) == (
        None,
        "pretix_invoice_exists",
    )


def test_no_invoice_for_a_partial_payment():
    assert logic.invoicing_request("yes", "SERVICES", "False", False, True) == (
        None,
        "partial_payment",
    )


def test_return_hint():
    # Valeur constatee en recette sur l'environnement de test de Mobupay.
    assert logic.return_hint("success") == "done"
    assert logic.return_hint("SUCCESS") == "done"
    assert logic.return_hint("cancelled") == "cancel"
    assert logic.return_hint("failed") == "error"
    assert logic.return_hint("n'importe quoi") is None
    assert logic.return_hint(None) is None
