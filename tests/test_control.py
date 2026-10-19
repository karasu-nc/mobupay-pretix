"""Reglages du moyen de paiement, par les vraies pages de l'administration pretix."""

import pytest
import requests
from django.contrib.messages import get_messages
from django_scopes import scopes_disabled
from pretix.base.models import Team, User

from .conftest import API, LIVE_KEY, LIVE_SECRET, TEST_KEY, TEST_SECRET

SECRET_URL = API + "/api/v1/webhooks/signing-secret"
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
            all_organizer_permissions=True,
        )
        team.members.add(user)
    client.force_login(user)
    session = client.session
    session["pretix_auth_long_session"] = True
    session.save()
    return user


def settings_url():
    return "/control/event/mobulia/concert/settings/payment/mobupay"


def form(**overrides):
    data = {
        PREFIX + "_enabled": "on",
        PREFIX + "api_key_live": "*****",
        PREFIX + "api_key_test": "*****",
        PREFIX + "send_order_details": "on",
        PREFIX + "send_customer_details": "on",
        PREFIX + "invoicing": "no",
        PREFIX + "operation_type": "SERVICES",
        PREFIX + "_restrict_to_sales_channels": "web",
        PREFIX + "api_base": "https://api.mobupay.nc",
    }
    data.update({PREFIX + k: v for k, v in overrides.items()})
    return {k: v for k, v in data.items() if v is not None}


def secret_for(key, secret):
    """Reponse du simulateur qui ne rend le secret qu'a la bonne cle."""

    def callback(request):
        if request.headers["Authorization"] == "Bearer " + key:
            return (200, {}, '{"webhookSecret": "%s"}' % secret)
        return None

    return callback


def answer_secrets(api, live=LIVE_SECRET, test=TEST_SECRET):
    def callback(request):
        auth = request.headers["Authorization"]
        if auth.startswith("Bearer sk_live_"):
            return (200, {}, '{"webhookSecret": "%s"}' % live)
        return (200, {}, '{"webhookSecret": "%s"}' % test)

    api.add_callback("GET", SECRET_URL, callback=callback)


def errors(response):
    return response.context["form"].errors if response.context else {}


def test_settings_page_shows_the_connection_state(client, admin, event):
    response = client.get(settings_url())
    assert response.status_code == 200
    html = response.content.decode()
    assert "Live API key" in html or "Clé API de production" in html
    assert "/mobulia/concert/mobupay/webhook/" in html
    assert "/control/event/mobulia/concert/mobupay/verify/" in html
    # Les cles ne sont jamais renvoyees au navigateur.
    assert LIVE_KEY not in html and TEST_KEY not in html


def test_saving_checks_the_keys_and_fetches_the_secrets(client, admin, event, api):
    event.settings.delete(PREFIX + "webhook_secret_live")
    event.settings.delete(PREFIX + "webhook_secret_test")
    answer_secrets(api, live="whsec_nouveau_live", test="whsec_nouveau_test")
    response = client.post(settings_url(), form(api_key_live="sk_live_nouvelle_cle"))
    assert response.status_code == 302, errors(response)
    event.settings.flush()
    assert event.settings.get(PREFIX + "api_key_live") == "sk_live_nouvelle_cle"
    assert event.settings.get(PREFIX + "webhook_secret_live") == "whsec_nouveau_live"
    assert event.settings.get(PREFIX + "webhook_secret_test") == "whsec_nouveau_test"
    assert event.settings.get(PREFIX + "check_live", as_type=dict)["status"] == "ok"
    sent = [c.request.headers["Authorization"] for c in api.calls]
    assert sent == ["Bearer sk_live_nouvelle_cle", "Bearer " + TEST_KEY]


def test_test_key_in_the_live_field_is_refused(client, admin, event, api):
    response = client.post(settings_url(), form(api_key_live="sk_test_par_erreur"))
    assert response.status_code == 200
    assert PREFIX + "api_key_live" in errors(response)
    event.settings.flush()
    assert event.settings.get(PREFIX + "api_key_live") == LIVE_KEY


def test_live_key_in_the_test_field_is_refused(client, admin, event, api):
    response = client.post(settings_url(), form(api_key_test="sk_live_par_erreur"))
    assert PREFIX + "api_key_test" in errors(response)


def test_garbage_key_is_refused(client, admin, event, api):
    response = client.post(settings_url(), form(api_key_live="cle_inconnue"))
    assert PREFIX + "api_key_live" in errors(response)


def test_key_refused_by_mobupay_is_not_saved(client, admin, event, api):
    api.add("GET", SECRET_URL, json={"message": "Clé API invalide."}, status=401)
    response = client.post(settings_url(), form(api_key_live="sk_live_revoquee"))
    assert response.status_code == 200
    assert PREFIX + "api_key_live" in errors(response)
    event.settings.flush()
    assert event.settings.get(PREFIX + "api_key_live") == LIVE_KEY


def test_unreachable_mobupay_never_blocks_saving(client, admin, event, api):
    api.add("GET", SECRET_URL, body=requests.exceptions.ConnectTimeout("t"))
    response = client.post(settings_url(), form(api_key_live="sk_live_nouvelle_cle"))
    assert response.status_code == 302, errors(response)
    event.settings.flush()
    assert event.settings.get(PREFIX + "api_key_live") == "sk_live_nouvelle_cle"
    assert (
        event.settings.get(PREFIX + "check_live", as_type=dict)["status"]
        == "unreachable"
    )
    page = client.get(settings_url()).content.decode()
    assert "could not be reached" in page or "joignable" in page


def test_at_least_one_key_is_required(client, admin, event, api):
    response = client.post(settings_url(), form(api_key_live="", api_key_test=""))
    assert PREFIX + "api_key_live" in errors(response)


def test_disabled_provider_is_not_checked(client, admin, event, api):
    response = client.post(settings_url(), form(_enabled=None, api_key_live=""))
    assert response.status_code == 302, errors(response)
    assert len(api.calls) == 0


def test_mobupay_invoicing_is_refused_when_pretix_invoices(client, admin, event, api):
    event.settings.set("invoice_generate", "True")
    answer_secrets(api)
    response = client.post(settings_url(), form(invoicing="yes"))
    assert PREFIX + "invoicing" in errors(response)
    event.settings.set("invoice_generate", "admin")
    response = client.post(settings_url(), form(invoicing="yes"))
    assert response.status_code == 302, errors(response)


def test_unsupported_currency_cannot_be_enabled(client, admin, event, api):
    with scopes_disabled():
        event.currency = "USD"
        event.save()
    response = client.post(settings_url(), form())
    assert PREFIX + "_enabled" in errors(response)


def test_check_connection_button(client, admin, event, api):
    answer_secrets(api)
    response = client.post("/control/event/mobulia/concert/mobupay/verify/", {})
    assert response.status_code == 302
    assert response["Location"] == settings_url()
    levels = [m.level_tag for m in get_messages(response.wsgi_request)]
    # Production et test verifies ; l'adresse de test (http://example.com) n'est pas
    # en HTTPS : avertissement. pretix prefixe les niveaux par « alert- ».
    assert levels.count("alert-success") == 2
    assert "alert-warning" in levels


def test_check_connection_reports_the_invoicing_module(client, admin, event, api):
    event.settings.set(PREFIX + "invoicing", "yes")
    answer_secrets(api)
    api.add(
        "GET",
        API + "/api/v1/billing/settings",
        json={"moduleState": "suspendu_impaye"},
    )
    response = client.post("/control/event/mobulia/concert/mobupay/verify/", {})
    texts = [str(m) for m in get_messages(response.wsgi_request)]
    assert any("suspended" in t or "suspendu" in t for t in texts)


def test_check_connection_requires_the_payment_settings_permission(
    client, organizer, event
):
    with scopes_disabled():
        user = User.objects.create_user("lecteur@example.nc", "motdepasse-de-test")
        team = Team.objects.create(
            organizer=organizer,
            name="Lecture",
            all_events=True,
            limit_event_permissions={"event.orders:read": True},
        )
        team.members.add(user)
    client.force_login(user)
    response = client.post("/control/event/mobulia/concert/mobupay/verify/", {})
    assert response.status_code == 403
