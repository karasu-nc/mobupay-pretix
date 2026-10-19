"""Noyau arithmetique : les memes cas que les bancs d'essai des autres connecteurs."""

from decimal import Decimal

from pretix_mobupay import order_payload as core


def test_minor_units_xpf_has_no_subunit():
    assert core.to_minor_units(Decimal("5000.00"), "XPF") == 5000
    assert core.to_minor_units(Decimal("11655"), "xpf") == 11655


def test_minor_units_eur_in_cents():
    assert core.to_minor_units(Decimal("11.99"), "EUR") == 1199
    assert core.to_minor_units("0.10", "EUR") == 10


def test_minor_units_rounds_half_up_like_php():
    # Python arrondit 0.125 * 100 a 12 (arrondi bancaire) ; PHP et le SDK a 13.
    assert core.to_minor_units(Decimal("0.125"), "EUR") == 13
    assert core.to_minor_units(Decimal("2.5"), "XPF") == 3


def test_trim_label_strips_markup_and_spaces():
    assert core.trim_label("  <b>Billet</b>\n  adulte ") == "Billet adulte"
    assert core.trim_label("", "Article") == "Article"
    assert len(core.trim_label("x" * 500)) == core.MAX_LABEL


def test_percent_tax_in_hundredths_of_percent():
    assert core.percent_tax(Decimal("11"), "TGC") == [
        {"id": "TGC", "type": "PERCENTAGE", "value": 1100}
    ]
    # Le demi-point ne doit jamais se perdre.
    assert core.percent_tax(Decimal("5.5"), "TVA")[0]["value"] == 550
    assert core.percent_tax(Decimal("0"), "TGC") == []
    assert core.percent_tax(Decimal("3"), "", "Taxe")[0]["id"] == "Taxe"


def test_compose_line_exact_division():
    line = core.compose_line("Adulte", 2, 10000, 10000, [{"id": "TGC"}])
    assert line == {
        "product": "Adulte",
        "unitPrice": 5000,
        "quantity": 2,
        "taxDetail": [{"id": "TGC"}],
    }


def test_compose_line_rounds_up_and_discounts_the_difference():
    # 3 billets pour 1000 : le prix unitaire entier est arrondi au superieur, l'ecart
    # part en remise de ligne, et le net reste exact.
    line = core.compose_line("Lot", 3, 1000, 1000)
    assert line["unitPrice"] == 334
    assert line["discount"] == 2
    assert core.sum_items([line]) == 1000


def test_compose_line_fractional_quantity_goes_to_description():
    line = core.compose_line("Vrac", Decimal("1.35"), 270, 270, None, "Qté : %s")
    assert line["quantity"] == 1
    assert line["description"] == "Qté : 1.35"
    assert line["unitPrice"] == 270


def test_compose_line_refuses_negative_net():
    assert core.compose_line("Avoir", 1, 0, -100) is None


def test_reconcile_untouched_when_exact():
    items = [{"product": "A", "unitPrice": 5000, "quantity": 2}]
    result = core.reconcile(items, 0, 10000)
    assert result == {"items": items, "discount": 0, "adjusted": False}


def test_reconcile_excess_becomes_order_discount():
    items = [{"product": "A", "unitPrice": 5000, "quantity": 2}]
    result = core.reconcile(items, 0, 9999)
    assert result["discount"] == 1
    assert result["adjusted"] is True
    assert core.sum_items(result["items"]) - result["discount"] == 9999


def test_reconcile_shortfall_lands_on_last_line():
    items = [
        {"product": "A", "unitPrice": 1000, "quantity": 1},
        {"product": "B", "unitPrice": 333, "quantity": 3},
    ]
    result = core.reconcile(items, 0, 2001)
    assert result["adjusted"] is True
    assert core.sum_items(result["items"]) - result["discount"] == 2001
    # Les prix affiches de la premiere ligne n'ont pas bouge.
    assert result["items"][0] == items[0]
    # La ligne d'origine n'est pas modifiee en place.
    assert items[1]["unitPrice"] == 333


def test_reconcile_without_items_gives_up():
    assert core.reconcile([], 0, 100) is None


def test_put_never_writes_empty_values():
    target = {}
    core.put(target, "city", "  ")
    core.put(target, "email", None)
    core.put(target, "street", " 1 rue Anatole France ")
    assert target == {"street": "1 rue Anatole France"}


def test_compose_address_canonical_form():
    address = core.compose_address(
        street="1 rue Anatole France",
        complement="BP 123",
        city="Nouméa",
        postal_code="98800",
        country="nc",
        company="Mobulia",
        first_name="Jean",
        last_name="Dupont",
    )
    assert address == {
        "street": "1 rue Anatole France",
        "complement": "BP 123",
        "city": "Nouméa",
        "postalCode": "98800",
        "country": "NC",
        "label": "Mobulia",
        "firstName": "Jean",
        "lastName": "Dupont",
    }
    assert "street2" not in address and "line1" not in address
