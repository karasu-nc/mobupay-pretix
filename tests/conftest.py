import json
import pytest
import responses
from datetime import timedelta
from decimal import Decimal
from django.utils.timezone import now
from django_scopes import scopes_disabled
from i18nfield.strings import LazyI18nString
from pretix.base.models import (
    Event,
    InvoiceAddress,
    Item,
    Order,
    OrderFee,
    OrderPayment,
    OrderPosition,
    Organizer,
    Quota,
)
from pretix.multidomain.urlreverse import eventreverse

from pretix_mobupay import sync
from pretix_mobupay.client import sign
from pretix_mobupay.payment import key_fingerprint

API = "https://api.mobupay.nc"
LIVE_KEY = "sk_live_cle_de_production"
TEST_KEY = "sk_test_cle_de_test"
LIVE_SECRET = "whsec_secret_production"
TEST_SECRET = "whsec_secret_test"


def store_secret(event, env, key, secret):
    """Pose un secret de signature tel que le plugin le range : lie a sa cle."""
    event.settings.set("payment_mobupay_webhook_secret_" + env, secret)
    event.settings.set(
        "payment_mobupay_webhook_secret_%s_key" % env, key_fingerprint(key)
    )


@pytest.fixture
def organizer(db):
    with scopes_disabled():
        return Organizer.objects.create(name="Mobulia", slug="mobulia")


@pytest.fixture
def event(organizer):
    with scopes_disabled():
        event = Event.objects.create(
            organizer=organizer,
            name="Concert au Mont-Dore",
            slug="concert",
            currency="XPF",
            date_from=now() + timedelta(days=30),
            plugins="pretix_mobupay",
            live=True,
        )
        event.settings.set("locales", ["fr", "en"])
        event.settings.set("locale", "fr")
        event.settings.set("payment_mobupay__enabled", True)
        event.settings.set("payment_mobupay_api_key_live", LIVE_KEY)
        event.settings.set("payment_mobupay_api_key_test", TEST_KEY)
        store_secret(event, "live", LIVE_KEY, LIVE_SECRET)
        store_secret(event, "test", TEST_KEY, TEST_SECRET)
        return event


@pytest.fixture
def tax_rule(event):
    with scopes_disabled():
        return event.tax_rules.create(
            name=LazyI18nString({"fr": "TGC", "en": "TGC"}),
            rate=Decimal("11.00"),
            price_includes_tax=True,
        )


@pytest.fixture
def items(event, tax_rule):
    with scopes_disabled():
        adult = Item.objects.create(
            event=event,
            name=LazyI18nString({"fr": "Billet adulte", "en": "Adult ticket"}),
            default_price=Decimal("5000"),
            tax_rule=tax_rule,
        )
        child = Item.objects.create(
            event=event,
            name=LazyI18nString({"fr": "Billet enfant", "en": "Child ticket"}),
            default_price=Decimal("2500"),
            tax_rule=tax_rule,
        )
        quota = Quota.objects.create(event=event, name="Salle", size=100)
        quota.items.add(adult, child)
        return {"adult": adult, "child": child}


def _tax(price, rate=Decimal("11.00")):
    return (price * rate / (100 + rate)).quantize(Decimal("0.01"))


@pytest.fixture
def make_order(event, items, tax_rule):
    """Commande de deux billets adulte, un enfant et des frais de service : 13 100 XPF."""

    def make(testmode=False, with_address=True, status=Order.STATUS_PENDING):
        with scopes_disabled():
            order = Order.objects.create(
                event=event,
                email="client@example.nc",
                locale="fr",
                status=status,
                expires=now() + timedelta(days=3),
                total=Decimal("13100"),
                sales_channel=event.organizer.sales_channels.get(identifier="web"),
                testmode=testmode,
            )
            for positionid, item in enumerate(
                (items["adult"], items["adult"], items["child"]), start=1
            ):
                OrderPosition.objects.create(
                    order=order,
                    item=item,
                    variation=None,
                    price=item.default_price,
                    tax_rate=tax_rule.rate,
                    tax_value=_tax(item.default_price),
                    tax_rule=tax_rule,
                    positionid=positionid,
                )
            OrderFee.objects.create(
                order=order,
                fee_type=OrderFee.FEE_TYPE_SERVICE,
                value=Decimal("600"),
                tax_rate=tax_rule.rate,
                tax_value=_tax(Decimal("600")),
                tax_rule=tax_rule,
            )
            if with_address:
                InvoiceAddress.objects.create(
                    order=order,
                    company="Mobulia SARL",
                    is_business=True,
                    name_parts={
                        "_scheme": "given_family",
                        "given_name": "Jeanne",
                        "family_name": "Wayenece",
                    },
                    street="1 rue Anatole France\nImmeuble Le Kariba",
                    zipcode="98800",
                    city="Nouméa",
                    country="NC",
                )
            return order

    return make


@pytest.fixture
def order(make_order):
    return make_order()


@pytest.fixture
def payment(order):
    with scopes_disabled():
        return order.payments.create(
            provider="mobupay",
            state=OrderPayment.PAYMENT_STATE_CREATED,
            amount=order.total,
        )


@pytest.fixture
def provider(event):
    with scopes_disabled():
        return event.get_payment_providers()["mobupay"]


@pytest.fixture(autouse=True)
def api():
    """L'API Mobupay simulee, pour TOUS les tests : aucun ne doit joindre la vraie API.

    Chaque test declare les reponses qu'il attend ; une requete imprevue echoue comme
    une coupure reseau.
    """
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def opened(payment, payment_id="pay_1", status="pending", **extra):
    """Pose sur le paiement l'etat laisse par une session ouverte."""
    with scopes_disabled():
        info = {
            "paymentId": payment_id,
            "checkoutUrl": "https://pay.mobupay.nc/checkout?session=ses_1",
            "status": status,
            "attempt": 1,
            "testmode": payment.order.testmode,
        }
        info.update(extra)
        payment.info_data = info
        payment.save(update_fields=["info"])
        return payment


def webhook_url(event):
    return eventreverse(event, "plugins:pretix_mobupay:webhook")


def post_webhook(client, event, body, secret=LIVE_SECRET, headers=None):
    raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
    signed = sign(raw, secret) if secret else {}
    signed.update(headers or {})
    return client.post(
        webhook_url(event), data=raw, content_type="application/json", headers=signed
    )


def remote_payment(payment, payment_id="pay_1", status="captured", **extra):
    """Un paiement tel que `GET /api/v1/payments/{id}` le rend, en XPF."""
    body = {
        "id": payment_id,
        "status": status,
        "externalId": sync.external_id(payment),
        "originalAmount": str(int(payment.amount)),
        "amountCents": int(payment.amount * Decimal("0.838")),
        "originalCurrency": "XPF",
        "currency": "EUR",
    }
    body.update(extra)
    return body
