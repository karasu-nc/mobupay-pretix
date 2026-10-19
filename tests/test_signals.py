from django.utils import translation
from django_scopes import scopes_disabled
from pretix.base.signals import event_live_issues

from pretix_mobupay.payment import Mobupay


def live_issue_texts(event):
    with scopes_disabled(), translation.override("en"):
        return [
            str(response)
            for _receiver, response in event_live_issues.send(event)
            if response
        ]


def test_provider_is_registered(event):
    with scopes_disabled():
        assert isinstance(event.get_payment_providers()["mobupay"], Mobupay)


def test_disabled_by_default(organizer):
    from datetime import timedelta
    from django.utils.timezone import now
    from pretix.base.models import Event

    with scopes_disabled():
        event = Event.objects.create(
            organizer=organizer,
            name="Autre",
            slug="autre",
            currency="XPF",
            date_from=now() + timedelta(days=3),
            plugins="pretix_mobupay",
        )
        provider = event.get_payment_providers()["mobupay"]
        assert not provider.is_enabled
        assert provider.settings.get("send_order_details", as_type=bool) is True
        assert provider.settings.get("send_customer_details", as_type=bool) is True
        assert provider.settings.get("invoicing") == "no"
        assert provider.settings.get("operation_type") == "SERVICES"


def test_no_live_issue_when_configured(event):
    assert not any("Mobupay" in t for t in live_issue_texts(event))


def test_live_issue_without_live_key(event):
    event.settings.set("payment_mobupay_api_key_live", "")
    assert any("no live API key" in t for t in live_issue_texts(event))


def test_live_issue_in_another_currency(event):
    with scopes_disabled():
        event.currency = "USD"
        event.save()
    assert any("EUR and XPF" in t for t in live_issue_texts(event))


def test_no_live_issue_when_disabled(event):
    event.settings.set("payment_mobupay__enabled", False)
    event.settings.set("payment_mobupay_api_key_live", "")
    assert not any("Mobupay" in t for t in live_issue_texts(event))
