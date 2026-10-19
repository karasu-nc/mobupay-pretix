"""Noyau arithmetique de construction de l'objet `order` Mobupay.

Portage du noyau partage par tous les connecteurs Mobupay : `\\Mobupay\\OrderPayload` du
SDK PHP (WooCommerce, PrestaShop, Magento) et `mobupay_order_payload` du module Odoo. Les
regles sont les MEMES, et elles ne sont pas des preferences : chacune vient d'un piege
reel, trouve en recette sur l'un des connecteurs.

Ce module n'importe RIEN de pretix ni de Django, volontairement : il se verifie sans
instance (`tests/test_order_payload.py`). Seule difference avec le portage Odoo : les
montants arrivent en `Decimal` (c'est le type de pretix), jamais en flottant, et
l'arrondi est l'arrondi commercial du `round()` de PHP, pas l'arrondi bancaire de Python.

─────────────────────────────────────────────────────────────────────────────
LES REGLES QUE CE NOYAU FAIT RESPECTER
─────────────────────────────────────────────────────────────────────────────

1. LES PRIX SONT TAXE COMPRISE. `isInclTaxAmount` vaut `true` par defaut cote API :
   les `unitPrice` recus sont compris comme des montants TTC, et c'est le serveur qui
   extrait le HT pour la facture.

2. LA SOMME DOIT TOMBER EXACTEMENT SUR LE MONTANT. `validateOrderAmounts()` exige
   Somme(unitPrice x quantity - remise de ligne) - remise de commande = amount, a
   l'unite pres et SANS MARGE. Un ecart d'une seule unite refuse le paiement.

3. UNE REMISE DE QUELQUES CENTIMES PEUT APPARAITRE SANS AUCUNE REMISE REELLE.
   `unitPrice` est un entier : un total de ligne qui ne se divise pas exactement par
   la quantite est arrondi au superieur, et l'ecart part en remise de ligne. Le net,
   la base imposable et le total restent EXACTS.

4. EN CAS DE DOUTE, ON RENONCE AU DETAIL, JAMAIS AU PAIEMENT. Chaque fonction rend
   `None` plutot qu'une valeur dont elle n'est pas sure, et l'appelant retombe sur la
   charge minimale. Un detail manquant est un desagrement ; un paiement refuse est une
   vente perdue.
"""

import re
from decimal import ROUND_HALF_UP, Decimal

MAX_LABEL = 200

#: Devises sans sous-unite. Le XPF en fait partie : 5 000 XPF valent 5000, pas 500000.
#: Se tromper ici multiplie ou divise par cent tous les montants d'une billetterie
#: caledonienne.
ZERO_DECIMAL_CURRENCIES = {"XPF"}


def _decimal(value):
    if isinstance(value, Decimal):
        return value
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _round(value):
    """Arrondi commercial (demi vers le haut), comme le `round()` de PHP."""
    return int(_decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _ceil_div(numerator, denominator):
    """Division entiere arrondie au superieur, sans passer par un flottant."""
    return -((-int(numerator)) // int(denominator))


def to_minor_units(amount, currency_iso):
    """Convertit un montant decimal en unite mineure."""
    factor = 1 if (currency_iso or "").upper() in ZERO_DECIMAL_CURRENCIES else 100
    return _round(_decimal(amount) * factor)


def trim_label(label, fallback="Article"):
    """Libelle propre, sans balise ni espaces multiples, borne a MAX_LABEL."""
    text = re.sub(r"<[^>]*>", "", str(label or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return fallback
    return text[:MAX_LABEL]


def percent_tax(rate, label, fallback_label="Taxe"):
    """Une taxe en pourcentage, exprimee en CENTIEMES DE POURCENT.

    Convention unique des connecteurs : 1 % = 100. Une TGC a 11 % vaut donc 1100 et une
    TVA a 5,5 % vaut 550. Le demi-point ne doit jamais se perdre.

    Le libelle vient des DONNEES de la billetterie, jamais d'une table par pays : « TGC »
    pour un organisateur caledonien, « TVA » pour un francais, sans une ligne de code
    par juridiction.
    """
    hundredths = _round(_decimal(rate) * 100)
    if hundredths <= 0:
        return []
    return [
        {
            "id": trim_label(label, fallback_label),
            "type": "PERCENTAGE",
            "value": hundredths,
        }
    ]


def compose_line(
    label,
    quantity,
    gross_ttc,
    net_ttc,
    tax_detail=None,
    quantity_label="Quantité : %s",
    fallback_label="Article",
):
    """Compose une ligne a partir de son brut et de son net, tous deux TAXE COMPRISE.

    :param gross_ttc: total de ligne AVANT remise, en unite mineure
    :param net_ttc: total de ligne APRES remise, en unite mineure
    :return: la ligne, ou `None` si elle est incoherente (l'appelant degrade alors la
        charge)
    """
    if net_ttc < 0:
        return None

    description = None
    quantity = _decimal(quantity)
    qty = _round(quantity)
    if abs(quantity - qty) > Decimal("0.0001") or qty < 1:
        # Quantite fractionnaire : l'API veut un entier. On ramene a 1 et la quantite
        # reelle passe en description, ou elle reste lisible sur la facture du client.
        description = quantity_label % (_format_quantity(quantity),)
        qty = 1

    unit_price = _ceil_div(max(gross_ttc, net_ttc), qty)
    discount = unit_price * qty - net_ttc
    if discount < 0:
        return None  # ne devrait pas arriver, mais on ne devine pas

    line = {
        "product": trim_label(label, fallback_label),
        "unitPrice": unit_price,
        "quantity": qty,
    }
    if description is not None:
        line["description"] = description
    if discount > 0:
        line["discount"] = discount
    if tax_detail:
        line["taxDetail"] = tax_detail
    return line


def _format_quantity(quantity):
    """Quantite lisible : « 1.35 » et non « 1.3500000000000001 »."""
    text = ("%.4f" % float(quantity)).rstrip("0").rstrip(".")
    return text or "0"


def sum_items(items):
    """Somme des lignes, exactement comme le serveur la calcule."""
    total = 0
    for line in items:
        total += int(line["unitPrice"]) * int(line["quantity"]) - int(
            line.get("discount", 0)
        )
    return total


def reconcile(items, order_discount, amount):
    """Rend la somme des lignes exactement egale au montant (regle 2).

    Deux cas, dans cet ordre de preference :
      - somme trop GRANDE : l'ecart part en remise de niveau commande, ce qui n'altere
        aucun prix affiche ;
      - somme trop PETITE : on compense sur la DERNIERE ligne, en augmentant son prix
        unitaire du minimum necessaire et en absorbant le depassement dans sa remise,
        de sorte que sa contribution augmente de l'ecart exact.

    :return: `{'items', 'discount', 'adjusted'}`, ou `None` si le compte ne tombe pas
        juste : on ne renvoie jamais une charge dont on n'est pas sur.
    """
    items = [dict(line) for line in items]
    expected = sum_items(items) - order_discount

    if expected == amount:
        return {"items": items, "discount": order_discount, "adjusted": False}

    if expected > amount:
        return {
            "items": items,
            "discount": order_discount + (expected - amount),
            "adjusted": True,
        }

    missing = amount - expected
    if not items:
        return None
    last = items[-1]
    qty = int(last["quantity"])
    if qty < 1:
        return None
    delta = _ceil_div(missing, qty)
    last["unitPrice"] = int(last["unitPrice"]) + delta
    overshoot = delta * qty - missing
    if overshoot > 0:
        last["discount"] = int(last.get("discount", 0)) + overshoot

    if sum_items(items) - order_discount != amount:
        return None

    return {"items": items, "discount": order_discount, "adjusted": True}


def put(target, key, value):
    """N'ecrit que les valeurs non vides.

    L'API distingue « absent » de « vide », et une chaine vide sur un champ d'adresse
    compte comme une mention renseignee, donc comme une facture emissible alors qu'elle
    ne l'est pas.
    """
    text = str(value or "").strip()
    if text:
        target[key] = text


def compose_address(
    street="",
    complement="",
    city="",
    postal_code="",
    country="",
    company="",
    first_name="",
    last_name="",
    phone="",
    email="",
    street_number="",
):
    """Adresse au format attendu par l'API, dans sa FORME CANONIQUE.

    `street` + `complement`, jamais `street2` ni `line1` : `OrderAddressSchema` ne
    definit pas `street2`, et la validation supprime les cles inconnues en silence. Une
    adresse incomplete, c'est une facture non emissible.

    Le pays part en code ISO 3166-1 alpha-2 : l'API refuse un nom en clair, et c'est
    aussi ce qu'attend le XML Factur-X.
    """
    out = {}
    put(out, "streetNumber", street_number)
    put(out, "street", street)
    put(out, "complement", complement)
    put(out, "city", city)
    put(out, "postalCode", postal_code)
    put(out, "country", str(country or "").strip().upper())
    # La raison sociale, quand le client l'a saisie, sert de libelle : c'est elle qui
    # doit figurer sur la facture d'un professionnel.
    put(out, "label", company)
    put(out, "firstName", first_name)
    put(out, "lastName", last_name)
    put(out, "phone", phone)
    put(out, "email", email)
    return out
