"""Lecture d'une commande pretix vers l'objet `order` de l'API Mobupay.

Ce fichier ne fait que LIRE une commande pretix. Toute l'arithmetique vit dans
`order_payload`, portage du noyau partage par tous les connecteurs : une divergence sur
ce calcul ne se voit pas en revue, elle se voit en production sous la forme d'un
paiement refuse.

─────────────────────────────────────────────────────────────────────────────
QUATRE REGLES PROPRES A PRETIX
─────────────────────────────────────────────────────────────────────────────

A. LES PRIX SONT DEJA TAXE COMPRISE. `OrderPosition.price` et `OrderFee.value` sont
   des montants bruts, correction d'arrondi comprise : leur somme est le total de la
   commande. On les prend tels quels, et `reconcile()` resorbe tout ecart residuel.

B. UN BILLET EST UNE POSITION. pretix n'a pas de quantite : deux billets adulte sont
   deux positions. On les regroupe (meme libelle, meme prix, meme taxe) pour que le
   client lise « 2 × Adulte » sur la page de paiement, et sur sa facture.

C. LES FRAIS SONT DES LIGNES. Frais de service, de paiement, d'envoi : chacun est une
   ligne, avec sa propre taxe, et figure ainsi sur la facture. Un frais negatif ne peut
   pas devenir une ligne (`unitPrice` n'accepte pas de negatif) : il part en remise de
   niveau commande.

D. UN PAIEMENT PARTIEL NE PORTE PAS DE DETAIL. Quand une carte cadeau ou un premier
   paiement couvre deja une partie de la commande, le montant a encaisser n'est plus
   la somme des lignes. Faire tomber la somme sur le solde deguiserait le reste en
   remise, et une facture porterait une base imposable fausse. On transmet alors le
   seul montant.
"""

from collections import OrderedDict
from django.utils.translation import gettext as _
from pretix.base.i18n import language
from pretix.base.models import InvoiceAddress

from . import order_payload as core


def build(order, payment, with_items=True, with_customer=True, invoicing=None):
    """Construit l'objet `order` de la session de paiement.

    :param order: `pretix.base.models.Order`
    :param payment: `OrderPayment` a encaisser ; son montant fait foi
    :param invoicing: l'objet `invoicing` deja decide par `logic.invoicing_request`
        (jamais deux facturations), ou `None`
    :return: `{'order': dict, 'degraded': bool, 'partial': bool, 'notes': [str]}`
    """
    event = order.event
    currency = event.currency.upper()
    amount = core.to_minor_units(payment.amount, currency)
    total = core.to_minor_units(order.total, currency)
    partial = amount != total
    notes = []
    degraded = False

    # Socle : ce qu'un connecteur minimal enverrait, et qui ne doit jamais regresser
    # quoi qu'il arrive plus bas. La reference est celle que pretix montre au client.
    payload = {"reference": order.full_code, "amount": amount, "currency": currency}

    # Les libelles (produits, frais, taxes) partent dans la langue de la commande :
    # c'est celle du client sur la page de paiement, et sur sa facture.
    with language(order.locale or event.settings.locale, event.settings.region):
        if with_items:
            if partial:
                degraded = True
                notes.append(
                    "items: paiement partiel (%s sur %s), detail abandonne"
                    % (amount, total)
                )
            else:
                built = _build_items(order, currency)
                if built is None:
                    degraded = True
                    notes.append("items: aucune ligne exploitable, detail abandonne")
                else:
                    reconciled = core.reconcile(
                        built["items"], built["discount"], amount
                    )
                    if reconciled is None:
                        degraded = True
                        notes.append(
                            "items: reconciliation impossible, detail abandonne"
                        )
                    else:
                        payload["items"] = reconciled["items"]
                        if reconciled["discount"] > 0:
                            payload["discount"] = reconciled["discount"]
                        if reconciled["adjusted"]:
                            notes.append("items: ecart d'arrondi resorbe")

        if with_customer:
            buyer = _build_buyer(order)
            if buyer:
                payload["buyer"] = buyer

    if invoicing:
        # Mention obligatoire comprise (`operationType`) : sans elle, la facture est
        # creee en brouillon et n'est JAMAIS emise (PLAN-619).
        payload["invoicing"] = dict(invoicing)

    return {"order": payload, "degraded": degraded, "partial": partial, "notes": notes}


def _build_items(order, currency):
    """Billets regroupes (regle B), puis frais (regle C)."""
    fallback_label = _("Item")
    tax_fallback = _("Tax")

    groups = OrderedDict()
    positions = order.positions.select_related(
        "item", "variation", "subevent", "tax_rule"
    ).order_by("positionid")
    for position in positions:
        gross = core.to_minor_units(position.price, currency)
        if gross <= 0:
            # Billet gratuit, ou produit inclus dans un forfait a prix nul : sans objet
            # sur la facture, et une ligne a zero y serait une anomalie comptable.
            continue
        label = _position_label(position)
        key = (label, gross, str(position.tax_rate), position.tax_rule_id)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "label": label,
                "unit": gross,
                "quantity": 0,
                "taxes": _taxes(position.tax_rate, position.tax_rule, tax_fallback),
            }
        group["quantity"] += 1

    items = []
    for group in groups.values():
        total = group["unit"] * group["quantity"]
        line = core.compose_line(
            group["label"],
            group["quantity"],
            total,
            total,
            group["taxes"],
            _("Quantity: %s"),
            fallback_label,
        )
        if line is not None:
            items.append(line)

    discount = 0
    for fee in order.fees.select_related("tax_rule").order_by("pk"):
        value = core.to_minor_units(fee.value, currency)
        if value == 0:
            continue
        if value < 0:
            discount += -value
            continue
        line = core.compose_line(
            _fee_label(fee),
            1,
            value,
            value,
            _taxes(fee.tax_rate, fee.tax_rule, tax_fallback),
            _("Quantity: %s"),
            fallback_label,
        )
        if line is not None:
            items.append(line)

    if not items:
        return None
    return {"items": items, "discount": discount}


def _position_label(position):
    """« Produit – Variante (date) » : ce que le client a choisi, tel qu'il l'a vu."""
    label = str(position.item.name)
    if position.variation_id:
        label = "%s – %s" % (label, position.variation.value)
    if position.subevent_id:
        # Dans une serie d'evenements, la date distingue deux billets du meme produit.
        label = "%s (%s)" % (label, position.subevent.get_date_range_display())
    return label


def _fee_label(fee):
    if fee.description:
        return str(fee.description)
    return str(fee.get_fee_type_display())


def _taxes(rate, rule, fallback_label):
    """Taxe d'une ligne, en centiemes de pourcent.

    Le libelle est le nom officiel que l'organisateur a donne a sa regle de taxe :
    « TGC » en Nouvelle-Caledonie, « TVA » en France. Aucune table par pays.
    """
    if not rate:
        return []
    label = str(rule.name) if rule is not None and rule.name else fallback_label
    return core.percent_tax(rate, label, fallback_label)


def _build_buyer(order):
    """Coordonnees de l'acheteur, depuis l'adresse de facturation de la commande.

    Tout est facultatif dans pretix : on envoie ce qui existe et on omet le reste, sans
    jamais envoyer de chaine vide (l'API distingue « absent » de « vide »). Le telephone
    part tel que pretix le stocke (E.164) : le serveur le normalise de toute facon.
    """
    buyer = {}
    if order.customer_id:
        core.put(buyer, "id", order.customer.identifier)
    email = order.email or ""
    phone = str(order.phone) if order.phone else ""
    core.put(buyer, "email", email)
    core.put(buyer, "phone", phone)

    try:
        address = order.invoice_address
    except InvoiceAddress.DoesNotExist:
        return buyer

    first_name, last_name = _split_name(address.name_parts, address.name)
    core.put(buyer, "firstName", first_name)
    core.put(buyer, "lastName", last_name)

    street, complement = _split_street(address.street)
    billing = core.compose_address(
        street=street,
        complement=complement,
        city=address.city,
        postal_code=address.zipcode,
        country=str(address.country) if address.country else "",
        company=address.company,
        first_name=first_name,
        last_name=last_name,
        phone=phone,
        email=email,
    )
    if billing:
        buyer["billingAddress"] = billing
    return buyer


def _split_name(parts, full_name):
    """Prenom et nom, depuis les composantes du schema de nom de l'evenement.

    Les schemas « prenom + nom » de pretix donnent les deux. Le schema « nom complet »
    ne les separe pas : on coupe au premier espace, comme le module Odoo, plutot que de
    tout mettre dans un seul champ que la facture afficherait mal.
    """
    parts = parts or {}
    given = str(parts.get("given_name") or "").strip()
    family = str(parts.get("family_name") or "").strip()
    if given or family:
        return given, family
    full_name = str(full_name or "").strip()
    if not full_name:
        return "", ""
    head, _sep, tail = full_name.partition(" ")
    return head, tail.strip()


def _split_street(street):
    """pretix saisit l'adresse sur plusieurs lignes : la premiere est la voie, les
    suivantes le complement (batiment, boite postale...)."""
    lines = [line.strip() for line in str(street or "").splitlines() if line.strip()]
    if not lines:
        return "", ""
    return lines[0], ", ".join(lines[1:])
