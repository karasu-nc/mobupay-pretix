import hashlib
import hmac
import json
import pytest
import requests
import responses

from pretix_mobupay.client import (
    MobupayClient,
    MobupayError,
    error_message,
    sign,
    verify_signature,
)

SECRET = "whsec_test"
BODY = b'{"id":"evt_1","type":"payment.captured","data":{"status":"captured"}}'


def test_v2_signature_accepted():
    headers = sign(BODY, SECRET, timestamp=1_000_000)
    event = verify_signature(BODY, headers, SECRET, now=1_000_100)
    assert event["id"] == "evt_1"


def test_headers_are_case_insensitive():
    headers = {k.lower(): v for k, v in sign(BODY, SECRET, timestamp=10).items()}
    assert verify_signature(BODY, headers, SECRET, now=10)["type"] == "payment.captured"


def test_v2_signature_on_a_reserialized_body_is_rejected():
    headers = sign(BODY, SECRET, timestamp=10)
    reserialized = json.dumps(json.loads(BODY)).encode()
    with pytest.raises(MobupayError, match="V2"):
        verify_signature(reserialized, headers, SECRET, now=10)


def test_v2_replay_outside_tolerance_is_rejected():
    headers = sign(BODY, SECRET, timestamp=1_000_000)
    with pytest.raises(MobupayError, match="fenêtre"):
        verify_signature(BODY, headers, SECRET, now=1_000_301)


def test_v2_with_wrong_secret_is_rejected():
    headers = sign(BODY, "whsec_other", timestamp=10)
    with pytest.raises(MobupayError):
        verify_signature(BODY, headers, SECRET, now=10)


def test_v1_fallback():
    signature = hmac.new(SECRET.encode(), BODY, hashlib.sha256).hexdigest()
    event = verify_signature(BODY, {"X-Mobupay-Signature": signature}, SECRET)
    assert event["id"] == "evt_1"
    with pytest.raises(MobupayError, match="V1"):
        verify_signature(BODY, {"X-Mobupay-Signature": "0" * 64}, SECRET)


def test_missing_signature_or_secret():
    with pytest.raises(MobupayError, match="absente"):
        verify_signature(BODY, {}, SECRET)
    with pytest.raises(MobupayError, match="manquant"):
        verify_signature(BODY, sign(BODY, SECRET), "")


def test_invalid_json_body():
    body = b"not json"
    with pytest.raises(MobupayError, match="illisible"):
        verify_signature(body, sign(body, SECRET, timestamp=5), SECRET, now=5)


def test_error_message_names_the_faulty_field():
    body = {
        "message": "La requête est invalide.",
        "fields": [{"field": "order.currency", "message": "EUR ou XPF attendu"}],
    }
    assert error_message(body, 400) == (
        "La requête est invalide. (order.currency : EUR ou XPF attendu)"
    )
    assert error_message({}, 502) == "Appel Mobupay en échec (HTTP 502)"


@responses.activate
def test_request_headers_and_idempotency():
    responses.add(
        responses.POST,
        "https://api.mobupay.nc/api/v1/payments/sessions",
        json={"paymentId": "pay_1", "checkoutUrl": "https://pay.mobupay.nc/c?s=1"},
    )
    client = MobupayClient("sk_test_abc", user_agent="UA")
    body = client.create_session({"order": {"amount": 1}}, "key-1")
    assert body["paymentId"] == "pay_1"
    sent = responses.calls[0].request
    assert sent.headers["Authorization"] == "Bearer sk_test_abc"
    assert sent.headers["Idempotency-Key"] == "key-1"
    assert sent.headers["User-Agent"] == "UA"
    assert json.loads(sent.body) == {"order": {"amount": 1}}


@responses.activate
def test_refund_sends_amount_cents_never_amount():
    responses.add(
        responses.POST,
        "https://api.mobupay.nc/api/v1/payments/pay_1/refund",
        json={"id": "re_1"},
    )
    MobupayClient("sk_live_abc").refund("pay_1", amount_minor=555, reason="pretix X")
    sent = json.loads(responses.calls[0].request.body)
    assert sent == {"amountCents": 555, "reason": "pretix X"}


@responses.activate
def test_api_error_carries_code_and_status():
    responses.add(
        responses.POST,
        "https://api.mobupay.nc/api/v1/payments/sessions",
        json={"message": "Facturation impossible", "code": "INVOICING_INCOMPLETE"},
        status=422,
    )
    with pytest.raises(MobupayError) as info:
        MobupayClient("sk_test_abc").create_session({}, "k")
    assert info.value.status == 422
    assert info.value.is_invoicing_error
    assert not info.value.is_auth_error


@responses.activate
def test_network_error():
    responses.add(
        responses.GET,
        "https://api.mobupay.nc/api/v1/webhooks/signing-secret",
        body=requests.exceptions.ConnectionError("boom"),
    )
    with pytest.raises(MobupayError) as info:
        MobupayClient("sk_test_abc").signing_secret()
    assert info.value.is_network_error


@responses.activate
def test_custom_api_base_and_secret():
    responses.add(
        responses.GET,
        "http://localhost:8765/api/v1/webhooks/signing-secret",
        json={"webhookSecret": "whsec_x"},
    )
    client = MobupayClient("sk_test_abc", api_base="http://localhost:8765/")
    assert client.signing_secret() == "whsec_x"


def test_client_requires_a_key():
    with pytest.raises(ValueError):
        MobupayClient("")


@responses.activate
def test_address_blocked_by_pretix_is_a_network_error():
    # pretix bloque les adresses privees en levant une erreur urllib3 brute.
    import urllib3

    responses.add(
        responses.GET,
        "http://10.0.0.1/api/v1/webhooks/signing-secret",
        body=urllib3.exceptions.HTTPError("Request to local address 10.0.0.1 blocked"),
    )
    with pytest.raises(MobupayError) as info:
        MobupayClient("sk_test_abc", api_base="http://10.0.0.1").signing_secret()
    assert info.value.is_network_error
    assert "blocked" in str(info.value)
