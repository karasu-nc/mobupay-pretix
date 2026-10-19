from decimal import Decimal
from django_scopes import scopes_disabled
from pretix.base.models import InvoiceAddress

from pretix_mobupay import order_builder, order_payload as core


def build(order, payment, **kwargs):
    with scopes_disabled():
        return order_builder.build(order, payment, **kwargs)


def test_full_payload(order, payment):
    built = build(order, payment)
    payload = built["order"]
    assert built["degraded"] is False
    assert built["partial"] is False
    assert payload["reference"] == order.full_code
    assert payload["amount"] == 13100
    assert payload["currency"] == "XPF"
    # Deux billets adulte regroupes, un enfant, puis les frais.
    assert payload["items"] == [
        {
            "product": "Billet adulte",
            "unitPrice": 5000,
            "quantity": 2,
            "taxDetail": [{"id": "TGC", "type": "PERCENTAGE", "value": 1100}],
        },
        {
            "product": "Billet enfant",
            "unitPrice": 2500,
            "quantity": 1,
            "taxDetail": [{"id": "TGC", "type": "PERCENTAGE", "value": 1100}],
        },
        {
            "product": "Frais de service",
            "unitPrice": 600,
            "quantity": 1,
            "taxDetail": [{"id": "TGC", "type": "PERCENTAGE", "value": 1100}],
        },
    ]
    assert core.sum_items(payload["items"]) == payload["amount"]
    assert "discount" not in payload


def test_labels_follow_the_order_language(order, payment):
    with scopes_disabled():
        order.locale = "en"
        order.save(update_fields=["locale"])
    payload = build(order, payment)["order"]
    assert payload["items"][0]["product"] == "Adult ticket"
    assert payload["items"][2]["product"] == "Service fee"


def test_buyer(order, payment):
    buyer = build(order, payment)["order"]["buyer"]
    assert buyer == {
        "email": "client@example.nc",
        "firstName": "Jeanne",
        "lastName": "Wayenece",
        "billingAddress": {
            "street": "1 rue Anatole France",
            "complement": "Immeuble Le Kariba",
            "city": "Nouméa",
            "postalCode": "98800",
            "country": "NC",
            "label": "Mobulia SARL",
            "firstName": "Jeanne",
            "lastName": "Wayenece",
            "email": "client@example.nc",
        },
    }


def test_full_name_scheme_is_split_on_first_space(make_order):
    order = make_order(with_address=False)
    with scopes_disabled():
        InvoiceAddress.objects.create(
            order=order,
            name_parts={"_scheme": "full", "full_name": "Marie-Claire de la Tour"},
            country="NC",
        )
        payment = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    buyer = build(order, payment)["order"]["buyer"]
    assert buyer["firstName"] == "Marie-Claire"
    assert buyer["lastName"] == "de la Tour"
    assert buyer["billingAddress"] == {
        "country": "NC",
        "firstName": "Marie-Claire",
        "lastName": "de la Tour",
        "email": "client@example.nc",
    }


def test_without_invoice_address(make_order):
    order = make_order(with_address=False)
    with scopes_disabled():
        payment = order.payments.create(
            provider="mobupay", state="created", amount=order.total
        )
    assert build(order, payment)["order"]["buyer"] == {"email": "client@example.nc"}


def test_options_off(order, payment):
    payload = build(order, payment, with_items=False, with_customer=False)["order"]
    assert payload == {"reference": order.full_code, "amount": 13100, "currency": "XPF"}


def test_partial_payment_sends_amount_only(order):
    # Une carte cadeau a deja couvert 3 100 XPF : le detail ne tomberait plus juste.
    with scopes_disabled():
        payment = order.payments.create(
            provider="mobupay", state="created", amount=Decimal("10000")
        )
    built = build(order, payment, invoicing={"enabled": True})
    assert built["partial"] is True
    assert built["degraded"] is True
    assert "items" not in built["order"]
    assert built["order"]["amount"] == 10000
    assert built["order"]["buyer"]["lastName"] == "Wayenece"


def test_free_positions_and_negative_fees(order, payment, items, tax_rule):
    with scopes_disabled():
        order.positions.create(
            item=items["child"],
            price=Decimal("0"),
            tax_rate=Decimal("0"),
            tax_value=Decimal("0"),
            positionid=9,
        )
        order.fees.create(
            fee_type="other",
            value=Decimal("-100"),
            tax_rate=Decimal("0"),
            tax_value=Decimal("0"),
            description="Geste commercial",
        )
        order.total = Decimal("13000")
        order.save(update_fields=["total"])
        payment.amount = order.total
        payment.save(update_fields=["amount"])
    payload = build(order, payment)["order"]
    assert [i["product"] for i in payload["items"]] == [
        "Billet adulte",
        "Billet enfant",
        "Frais de service",
    ]
    assert payload["discount"] == 100
    assert core.sum_items(payload["items"]) - payload["discount"] == 13000


def test_rounding_gap_is_absorbed(order, payment):
    with scopes_disabled():
        order.total = Decimal("13099")
        order.save(update_fields=["total"])
        payment.amount = order.total
        payment.save(update_fields=["amount"])
    built = build(order, payment)
    assert built["degraded"] is False
    payload = built["order"]
    assert core.sum_items(payload["items"]) - payload.get("discount", 0) == 13099
    assert "items: ecart d'arrondi resorbe" in built["notes"]


def test_invoicing_object_is_copied(order, payment):
    invoicing = {"enabled": True, "operationType": "SERVICES"}
    payload = build(order, payment, invoicing=invoicing)["order"]
    assert payload["invoicing"] == invoicing
    assert payload["invoicing"] is not invoicing
