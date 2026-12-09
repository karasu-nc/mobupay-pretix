"""Mode plateforme : une cle d'instance, une boutique Mobupay par organisateur."""

import json
import pytest
from datetime import timedelta
from django.core.management import CommandError, call_command
from django.utils import translation
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Event, Organizer, Team, User
from pretix.base.payment import PaymentException

from pretix_mobupay import platform
from pretix_mobupay.signals import live_issues

from .conftest import API, LIVE_KEY, TEST_KEY, opened, remote_payment
from .test_payment import SESSIONS, execute, sent, session_body

STORES_URL = "/control/organizer/mobulia/mobupay/stores/"
SETTINGS_URL = "/control/event/mobulia/concert/settings/payment/mobupay"


@pytest.fixture
def instance(event, monkeypatch):
    """Cle d'instance (`[mobupay]` de pretix.cfg, ici par l'environnement) ;
    l'evenement n'a plus de cles a lui."""
    monkeypatch.setenv("PRETIX_MOBUPAY_API_KEY_LIVE", LIVE_KEY)
    monkeypatch.setenv("PRETIX_MOBUPAY_API_KEY_TEST", TEST_KEY)
    event.settings.delete("payment_mobupay_api_key_live")
    event.settings.delete("payment_mobupay_api_key_test")


@pytest.fixture
def store(instance, organizer):
    platform.set_organizer_store(organizer, "PAITA")
    return "PAITA"


def store_obj(code="PAITA"):
    return {"id": "sto_" + code.lower(), "code": code, "name": "Boutique " + code}


def login(client, user, staff=False):
    client.force_login(user)
    session = client.session
    session["pretix_auth_long_session"] = True
    session.save()
    if staff:
        user.staffsession_set.create(date_start=now(), session_key=session.session_key)


@pytest.fixture
def org_admin(organizer):
    with scopes_disabled():
        user = User.objects.create_user("orga@example.nc", "motdepasse-de-test")
        team = Team.objects.create(
            organizer=organizer,
            name="Admins",
            all_events=True,
            all_event_permissions=True,
            all_organizer_permissions=True,
        )
        team.members.add(user)
    return user


@pytest.fixture
def staff_user(db):
    return User.objects.create_user(
        "equipe@karasu.nc", "motdepasse-de-test", is_staff=True
    )


# ── Cle et boutique ──────────────────────────────────────────────────────


def test_without_instance_key_nothing_changes(provider, event):
    assert not provider.platform_mode
    assert provider.api_key(False) == LIVE_KEY
    assert provider.ready(False)


def test_instance_key_replaces_the_event_keys(instance, provider, event):
    event.settings.set("payment_mobupay_api_key_live", "sk_live_cle_de_l_organisateur")
    assert provider.platform_mode
    assert provider.api_key(False) == LIVE_KEY
    assert provider.api_key(True) == TEST_KEY


def test_no_store_no_mobupay(instance, provider, event, order):
    assert not provider.ready(False)
    with scopes_disabled():
        assert not provider.is_allowed(_request(event), total=order.total)
        with translation.override("en"):
            assert "no Mobupay store" in str(live_issues(event))


def test_store_of_the_organizer_is_used(store, provider, event):
    assert provider.store() == "PAITA"
    assert provider.ready(False)
    with scopes_disabled():
        assert live_issues(event) is None


def test_event_override_wins(store, provider, event):
    platform.set_event_store(event, "BOURAIL")
    assert provider.store() == "BOURAIL"
    platform.set_event_store(event, "")
    assert provider.store() == "PAITA"


def test_override_copied_to_another_organizer_is_ignored(store, event):
    with scopes_disabled():
        other = Organizer.objects.create(name="Autre", slug="autre")
        copy = Event.objects.create(
            organizer=other,
            name="Copie",
            slug="copie",
            currency="XPF",
            date_from=now() + timedelta(days=30),
            plugins="pretix_mobupay",
        )
    copy.settings.set(
        platform.EVENT_STORE, {"organizer": event.organizer_id, "store": "PAITA"}
    )
    assert platform.event_store(copy) == ""


def test_store_setting_of_the_event_is_ignored(store, provider, event):
    """Le reglage `store_id` de l'evenement (modifiable par l'organisateur) ne compte
    plus : seule l'equipe de l'instance attribue les boutiques."""
    event.settings.set("payment_mobupay_store_id", "VOISIN")
    assert provider.store() == "PAITA"


def test_invalid_store_code_is_refused(organizer):
    with pytest.raises(ValueError):
        platform.set_organizer_store(organizer, "PAITA; DROP")


def test_changes_are_logged(store, organizer, event):
    with scopes_disabled():
        entry = (
            organizer.all_logentries()
            .filter(action_type="pretix_mobupay.store_changed")
            .last()
        )
    assert entry.parsed_data == {"store": "PAITA", "previous": ""}
    assert not platform.set_organizer_store(organizer, "PAITA")


def test_store_matches():
    assert platform.store_matches("PAITA", store_obj("PAITA"))
    assert platform.store_matches("paita", store_obj("PAITA"))
    assert platform.store_matches("sto_paita", store_obj("PAITA"))
    assert not platform.store_matches("PAITA", store_obj("BOURAIL"))
    assert platform.store_matches("PAITA", None)
    assert not platform.store_matches("PAITA", None, strict=True)
    assert not platform.store_matches("PAITA", {"id": "", "code": ""}, strict=True)
    assert not platform.store_matches("", store_obj("PAITA"), strict=True)


# ── Paiement ──────────────────────────────────────────────────────────────


def _request(event):
    from .test_payment import make_request

    return make_request(event)


def test_session_is_opened_on_the_store(store, provider, payment, api):
    api.add("POST", SESSIONS, json=session_body(store=store_obj()))
    url = execute(provider, payment)
    request, body = sent(api)
    assert body["storeId"] == "PAITA"
    assert request.headers["Authorization"] == "Bearer " + LIVE_KEY
    assert url.startswith("https://pay.mobupay.nc/")


def test_no_store_refuses_the_payment(instance, provider, payment, api):
    with pytest.raises(PaymentException):
        execute(provider, payment)
    assert not api.calls


def test_wrong_store_never_redirects(store, provider, payment, api):
    api.add("POST", SESSIONS, json=session_body(store=store_obj("BOURAIL")))
    with pytest.raises(PaymentException):
        execute(provider, payment)
    payment.refresh_from_db()
    assert payment.state == "failed"
    assert payment.info_data["error"] == "store_mismatch"


def test_session_without_store_never_redirects(store, provider, payment, api):
    api.add("POST", SESSIONS, json=session_body())
    with pytest.raises(PaymentException):
        execute(provider, payment)
    payment.refresh_from_db()
    assert payment.info_data["error"] == "store_mismatch"


def test_store_is_not_checked_outside_platform_mode(provider, payment, api, event):
    event.settings.set("payment_mobupay_store_id", "PAITA")
    api.add("POST", SESSIONS, json=session_body(store=store_obj("BOURAIL")))
    assert execute(provider, payment).startswith("https://pay.mobupay.nc/")


def test_session_records_the_store(store, provider, payment, api):
    api.add("POST", SESSIONS, json=session_body(store=store_obj()))
    execute(provider, payment)
    payment.refresh_from_db()
    assert payment.info_data["store"] == "PAITA"
    assert payment.info_data["storeId"] == "sto_paita"


def test_resume_on_a_reassigned_store_opens_a_new_session(
    store, provider, payment, api, organizer
):
    opened(payment, store="BOURAIL", storeId="sto_bourail")
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="pending", store=store_obj("BOURAIL")),
    )
    api.add("POST", SESSIONS, json=session_body("pay_2", store=store_obj()))
    execute(provider, payment)
    assert [c.request.method for c in api.calls] == ["GET", "POST"]
    payment.refresh_from_db()
    assert payment.info_data["paymentId"] == "pay_2"


def test_resume_keeps_a_session_on_the_right_store(store, provider, payment, api):
    opened(payment, store="PAITA", storeId="sto_paita")
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="pending", store=store_obj()),
    )
    assert execute(provider, payment).endswith("ses_1")
    assert len(api.calls) == 1


def test_unreachable_resume_never_reuses_a_session_of_another_store(
    store, provider, payment, api
):
    import requests

    opened(payment)  # session d'avant le mode plateforme : aucune boutique connue
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        body=requests.exceptions.ConnectTimeout("t"),
    )
    api.add("POST", SESSIONS, body=requests.exceptions.ConnectTimeout("t"))
    with pytest.raises(PaymentException):
        execute(provider, payment)


def test_paid_session_of_another_store_is_still_recorded(store, provider, payment, api):
    opened(payment, store="BOURAIL")
    api.add(
        "GET",
        API + "/api/v1/payments/pay_1",
        json=remote_payment(payment, status="captured", store=store_obj("BOURAIL")),
    )
    assert execute(provider, payment) is None
    payment.refresh_from_db()
    assert payment.state == "confirmed"


# ── Reglages et page de l'equipe ──────────────────────────────────────────


def test_organizer_never_sees_the_keys(client, org_admin, store, event):
    login(client, org_admin)
    response = client.get(SETTINGS_URL)
    html = response.content.decode()
    assert response.status_code == 200
    assert "payment_mobupay_api_key_live" not in html
    assert "payment_mobupay_store_id" not in html
    assert "PAITA" in html
    assert LIVE_KEY not in html and TEST_KEY not in html
    assert STORES_URL not in html


def test_organizer_cannot_assign_a_store(client, org_admin, instance, organizer):
    login(client, org_admin)
    response = client.post(STORES_URL, {"store": "VOISIN"})
    assert response.status_code in (302, 403)
    assert platform.organizer_store(organizer) == ""


def test_staff_assigns_the_stores(client, staff_user, instance, organizer, event):
    login(client, staff_user, staff=True)
    response = client.get(STORES_URL)
    assert response.status_code == 200
    response = client.post(
        STORES_URL, {"store": "PAITA", "event_%d" % event.pk: "BOURAIL"}
    )
    assert response.status_code == 302
    assert platform.organizer_store(organizer) == "PAITA"
    assert platform.event_store(event) == "BOURAIL"


def test_staff_page_validates_codes(client, staff_user, instance, organizer):
    login(client, staff_user, staff=True)
    response = client.post(STORES_URL, {"store": "pas un code"})
    assert response.status_code == 200
    assert platform.organizer_store(organizer) == ""


def test_settings_link_staff_to_the_store_page(client, staff_user, store, event):
    login(client, staff_user, staff=True)
    response = client.get(SETTINGS_URL)
    assert STORES_URL in response.content.decode()


def test_saving_settings_checks_the_instance_key(client, org_admin, store, api):
    calls = []

    def secret(request):
        calls.append(request.headers["Authorization"])
        return (200, {}, json.dumps({"webhookSecret": "whsec_x"}))

    api.add_callback("GET", API + "/api/v1/webhooks/signing-secret", callback=secret)
    login(client, org_admin)
    response = client.post(
        SETTINGS_URL,
        {
            "payment_mobupay__enabled": "on",
            "payment_mobupay_send_order_details": "on",
            "payment_mobupay_send_customer_details": "on",
            "payment_mobupay_invoicing": "no",
            "payment_mobupay_operation_type": "SERVICES",
            "payment_mobupay__restrict_to_sales_channels": "web",
        },
    )
    assert response.status_code == 302
    assert set(calls) == {"Bearer " + LIVE_KEY, "Bearer " + TEST_KEY}


# ── Commande de gestion ───────────────────────────────────────────────────


def test_management_command(instance, organizer, event, capsys):
    call_command("mobupay_store", "mobulia", "PAITA")
    assert platform.organizer_store(organizer) == "PAITA"
    call_command("mobupay_store", "mobulia", "BOURAIL", "--event", "concert")
    assert platform.event_store(event) == "BOURAIL"
    call_command("mobupay_store", "mobulia", "--clear", "--event", "concert")
    assert platform.event_store(event) == "PAITA"
    call_command("mobupay_store", "mobulia")
    assert "mobulia : PAITA" in capsys.readouterr().out
    with pytest.raises(CommandError):
        call_command("mobupay_store", "inconnu", "PAITA")
    with pytest.raises(CommandError):
        call_command("mobupay_store", "mobulia", "pas un code")
