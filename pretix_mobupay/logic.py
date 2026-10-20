"""Regles Mobupay qui ne dependent pas de pretix.

Portage de `mobupay_logic` du module Odoo : quels statuts Mobupay valent un
encaissement, quel montant controler et dans quelle unite, comment lire un paiement
relu par l'API, quelle cle pour quel environnement, et qui etablit les factures. Une
seule fonction decide de chaque regle : le depart du paiement, le webhook, la page de
retour et la reprise periodique passent tous par ici. Une regle ecrite deux fois finit
par diverger.

Aucun import de pretix ni de Django : tout se verifie hors instance
(`tests/test_logic.py`).
"""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from .order_payload import ZERO_DECIMAL_CURRENCIES, to_minor_units

#: Mobupay n'encaisse qu'en EUR et en XPF. Le moyen de paiement n'est pas propose
#: ailleurs, plutot que d'etre propose puis de refuser.
SUPPORTED_CURRENCIES = ("EUR", "XPF")

#: Etats qui valent un encaissement.
#:
#: `authorized` en fait partie : c'est le defaut d'un connecteur qui n'ecoute que
#: `captured`, corrige a l'echelle du produit par PLAN-236.
#:
#: `transit` aussi : le paiement est encaisse et les fonds sont en route vers le compte
#: du marchand (SDK Flutter `isPaid`, connecteurs Saleor et Sylius). Le module Odoo le
#: range parmi les etats en attente : une commande dont le webhook se perd, et que la
#: reprise ne relit qu'apres le passage en `transit`, resterait en attente pour
#: toujours alors que l'argent est encaisse.
DONE_STATES = ("captured", "authorized", "transit", "succeeded")
#: Session ouverte, le client n'a pas (encore) paye : rien a decider.
WAITING_STATES = ("pending",)
#: L'argent est en mouvement : le client ne doit pas lancer un second paiement.
PROCESSING_STATES = ("processing",)
CANCEL_STATES = ("cancelled", "canceled", "expired")
ERROR_STATES = ("failed", "refused", "declined")
#: Etats d'un paiement REMBOURSE. Ils ne changent pas le paiement d'origine : ils
#: annoncent un remboursement, que pretix reflete par un remboursement externe.
REFUND_STATES = ("refunded", "partially_refunded")
REFUND_EVENT_TYPES = ("payment.refunded", "payment.partially_refunded")


def status_of(data, event_type=""):
    """Statut porte par une donnee Mobupay, ou deduit du type d'evenement."""
    status = str((data or {}).get("status") or "").strip().lower()
    if status:
        return status
    kind = str(event_type or "").strip().lower()
    if kind.startswith("payment."):
        return kind.partition(".")[2]
    return ""


def transition(status):
    """Transition pretix pour un statut Mobupay.

    :return: 'done' | 'waiting' | 'processing' | 'cancel' | 'error' | 'refund' | None.
        `None` pour un statut inconnu : il ne doit RIEN decider, le taire vaut mieux
        que de marquer une commande payee sur un etat qu'on ne comprend pas.
    """
    s = str(status or "").strip().lower()
    if s in DONE_STATES:
        return "done"
    if s in WAITING_STATES:
        return "waiting"
    if s in PROCESSING_STATES:
        return "processing"
    if s in CANCEL_STATES:
        return "cancel"
    if s in ERROR_STATES:
        return "error"
    if s in REFUND_STATES:
        return "refund"
    return None


#: Statuts d'un remboursement EXECUTE. « completed » est ce que rend l'environnement de
#: test (recette du 2026-10-20) ; les autres valent pour un serveur qui les emploierait.
REFUND_DONE_STATES = ("completed", "succeeded", "refunded", "partially_refunded")


def refund_outcome(status):
    """Issue d'un remboursement d'apres son statut : 'done' | 'refused' | 'pending'.

    Un statut inconnu, ou absent, ne decide rien : le remboursement reste en cours, et
    le webhook de Mobupay le conclura (`sync._reflect_refund`).
    """
    s = str(status or "").strip().lower()
    if s in REFUND_DONE_STATES:
        return "done"
    if transition(s) in ("error", "cancel"):
        return "refused"
    return "pending"


#: Ce que Mobupay ajoute au retour du client dans le parametre `status` : « success »
#: apres un paiement abouti (constate en recette sur l'environnement de test de Mobupay,
#: le 2026-10-20) ; les autres valeurs se lisent comme des statuts.
RETURN_SUCCESS = ("success",)


def return_hint(status):
    """Transition qu'annonce le parametre `status` du retour. Un INDICE falsifiable,
    jamais une preuve : il ne confirme rien, il fait au plus patienter le client."""
    s = str(status or "").strip().lower()
    if s in RETURN_SUCCESS:
        return "done"
    return transition(s)


def transition_for(data, event_type=""):
    """Transition d'un evenement : un evenement de remboursement reste un
    remboursement, meme si sa donnee porte le statut du paiement (`captured`)."""
    if str(event_type or "").strip().lower() in REFUND_EVENT_TYPES:
        return "refund"
    return transition(status_of(data, event_type))


def external_id_of(data):
    """Identifiant pretix du paiement vise (`externalId`, renvoye tel quel par Mobupay)."""
    return str((data or {}).get("externalId") or "").strip()


def payment_id_of(data):
    """Identifiant Mobupay du paiement (`pay_...`) porte par une donnee."""
    return str((data or {}).get("paymentId") or "").strip()


def from_minor_units(amount, currency):
    """Unites mineures de la devise -> `Decimal` en unites majeures (ce que stocke pretix)."""
    if amount is None or amount == "":
        return None
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        return None
    factor = 1 if str(currency or "").upper() in ZERO_DECIMAL_CURRENCIES else 100
    return (value / factor).quantize(Decimal("0.01"))


def amount_matches(data, expected_amount, currency):
    """Le montant annonce par Mobupay est-il celui du paiement pretix ?

    LE PIEGE QUE CETTE FONCTION FERME. Un evenement Mobupay porte `amount` en CENTIMES
    EUR, l'unite interne, et `currency` vaut alors `EUR` meme pour un paiement en XPF.
    Le montant de la devise d'ORIGINE est dans `grossAmount`, sa devise dans
    `originalCurrency`. Comparer `amount` au montant d'un paiement en XPF mettrait tous
    les paiements caledoniens en erreur.

    :return: True, False, ou `None` quand la donnee ne porte pas le montant d'origine.
        `None` SAUTE le controle : mieux vaut ne pas controler que de rejeter un
        paiement encaisse sur une donnee incomplete.
    """
    data = data or {}
    gross = data.get("grossAmount")
    original_currency = data.get("originalCurrency")
    if gross in (None, "") or not original_currency:
        return None
    if str(original_currency).upper() != str(currency or "").upper():
        return False
    try:
        gross = int(Decimal(str(gross)))
    except (InvalidOperation, ValueError):
        return None
    return gross == to_minor_units(expected_amount, currency)


def payment_to_data(payment, external_id=""):
    """Forme un paiement relu par `GET /api/v1/payments/{id}` comme un evenement.

    La page de retour et la reprise appliquent ce qu'elles relisent par la MEME
    implementation qu'un webhook : une seule fonction decide des transitions.
    `GET` rend `originalAmount` en chaine et `amountCents` en centimes EUR ;
    `originalAmount` est absent d'un paiement saisi en EUR, ou il vaut `amountCents`.
    """
    payment = payment or {}
    original = payment.get("originalAmount")
    gross = original if original not in (None, "") else payment.get("amountCents")
    currency = payment.get("originalCurrency") or payment.get("currency")
    data = {
        "externalId": payment.get("externalId") or external_id,
        "status": payment.get("status") or "",
        "paymentId": payment.get("id") or payment.get("paymentId") or "",
    }
    if gross not in (None, "") and currency:
        try:
            data["grossAmount"] = int(Decimal(str(gross)))
            data["originalCurrency"] = currency
        except (InvalidOperation, ValueError):
            pass
    return data


def refund_of(data):
    """Le remboursement qu'annonce un evenement `payment.(partially_)refunded`.

    :return: `{'refund_id', 'amount_minor', 'currency'}` dans la devise d'origine, ou
        `None` si l'evenement ne porte pas le montant d'origine
        (`refundOriginalAmount`). Sans lui on ne cree rien : reconvertir les centimes
        EUR internes produirait un montant faux d'un franc.
    """
    data = data or {}
    amount = data.get("refundOriginalAmount")
    currency = data.get("originalCurrency")
    if amount in (None, "") or not currency or not data.get("refundId"):
        return None
    try:
        amount_minor = int(Decimal(str(amount)))
    except (InvalidOperation, ValueError):
        return None
    if amount_minor <= 0:
        return None
    return {
        "refund_id": str(data["refundId"]),
        "amount_minor": amount_minor,
        "currency": str(currency).upper(),
    }


# ── Cles et environnements ─────────────────────────────────────────────────


def key_environment(key):
    """'live' pour une cle `sk_live_`, 'test' pour `sk_test_`, None sinon."""
    key = (key or "").strip()
    if key.startswith("sk_live_"):
        return "live"
    if key.startswith("sk_test_"):
        return "test"
    return None


def key_matches_mode(key, testmode):
    """La cle et le mode de la commande doivent CONCORDER.

    pretix porte son propre etat (mode test de l'evenement, et `testmode` de chaque
    commande) et Mobupay porte le sien dans le prefixe de la cle. Une commande reelle
    payee avec une cle `sk_test_` croit encaisser et n'encaisse rien ; l'inverse
    encaisse REELLEMENT une commande de test.
    """
    return key_environment(key) == ("test" if testmode else "live")


def base_url_problem(base):
    """L'adresse publique de l'instance permet-elle a Mobupay d'y livrer ?

    :return: 'missing' | 'local' | 'not_https' | None
    """
    base = (base or "").strip()
    if not base:
        return "missing"
    host = (urlsplit(base if "//" in base else "//" + base).hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(
        (".local", ".localhost", ".test")
    ):
        return "local"
    if not base.lower().startswith("https://"):
        return "not_https"
    return None


def session_expired(expires_at, now=None, margin_seconds=60):
    """La session hebergee a-t-elle expire (ou va-t-elle expirer dans la minute) ?

    Une date illisible ou absente ne prouve rien : on considere la session vivante, et
    c'est le statut relu aupres de Mobupay qui tranche.
    """
    moment = _parse_moment(expires_at) if expires_at else None
    if moment is None:
        return False
    now = now or datetime.now(timezone.utc)
    return (moment - now).total_seconds() < margin_seconds


def _parse_moment(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


#: Une page de paiement est-elle encore reglable apres son expiration annoncee ? On
#: laisse une marge (horloges, paiement commence juste avant).
SESSION_GRACE_SECONDS = 3600
#: Sans date d'expiration connue, on relit une session close cote pretix un jour durant.
SESSION_UNKNOWN_LIFETIME_SECONDS = 86400


def session_may_still_pay(info, created, now=None):
    """La page Mobupay d'un paiement que pretix a clos peut-elle encore etre reglee ?

    pretix annule un paiement quand le client en relance un autre, ou que la commande
    change ; la page Mobupay deja ouverte, elle, reste payable jusqu'a son expiration.
    Tant qu'elle peut l'etre, il faut la relire : un paiement encaisse dessus ne doit pas
    rester sans trace dans pretix.
    """
    info = info or {}
    status = str(info.get("status") or "").strip().lower()
    if status in CANCEL_STATES or status in REFUND_STATES:
        return False  # expiree, annulee ou deja remboursee : plus rien a regler
    now = now or datetime.now(timezone.utc)
    expires = _parse_moment(info.get("expiresAt")) if info.get("expiresAt") else None
    if expires is not None:
        return (now - expires).total_seconds() < SESSION_GRACE_SECONDS
    if created is None:
        return False
    return (now - created).total_seconds() < SESSION_UNKNOWN_LIFETIME_SECONDS


def idempotency_key(external_id, fingerprint, attempt, suffix=""):
    """Cle d'idempotence d'une session de paiement.

    Mobupay garde la cle (marchand, cle) SANS limite de duree. L'identifiant pretix du
    paiement n'est unique que DANS son instance : une instance de recette, une
    restauration ou une seconde billetterie branchee sur le meme compte Mobupay
    repartirait des memes codes. Le module Odoo l'a appris en recette : la seconde base
    recevait la session, voire le paiement DEJA REGLE, de la premiere. L'empreinte, tiree
    du secret propre a la commande, rend la cle unique d'une instance a l'autre.

    `attempt` change quand la session precedente est morte (expiree, annulee, refusee)
    et qu'il faut en ouvrir une nouvelle pour le MEME paiement pretix : la meme cle
    rendrait la session morte.
    """
    return "pretix-%s-%s-%d%s" % (external_id, fingerprint, int(attempt), suffix)


def page_language(locale):
    """Langue de la page de paiement (`languageCode`) pour une commande passee dans
    `locale`, ou None pour laisser Mobupay choisir (le francais).

    Constate en recette le 2026-10-20 : Mobupay transmet ce code au prestataire de
    carte, qui refuse un code inconnu, et la creation de la session echoue alors (HTTP
    502). On n'envoie donc que `fr` et `en`, verifies : le francais pour une commande en
    francais, l'anglais pour toutes les autres. Seuls les champs de carte suivent la
    langue, le reste de la page Mobupay reste en francais.
    """
    base = str(locale or "").strip().lower().replace("_", "-").split("-")[0]
    if not base:
        return None
    return "fr" if base == "fr" else "en"


# ── Facturation : jamais deux factures pour une vente ─────────────────────

#: Reglage « Qui etablit les factures ». `no` = pretix etablit les factures, Mobupay
#: n'en etablit aucune. Memes valeurs techniques que les autres connecteurs.
INVOICING_BY_MOBUPAY = ("yes", "yes_send")
OPERATION_TYPES = ("GOODS", "SERVICES", "MIXED")
#: Une billetterie vend des prestations de services (acces a un evenement).
DEFAULT_OPERATION_TYPE = "SERVICES"
#: Reglages pretix « Generer des factures » compatibles avec une facture Mobupay :
#: pretix n'en etablit jamais tout seul, ni a la demande du client. `admin` laisse
#: l'organisateur en etablir une a la main, ce qui reste son geste.
PRETIX_INVOICING_COMPATIBLE = ("False", "admin")


def pretix_invoicing_conflict(invoice_generate):
    """pretix etablit-il deja des factures tout seul (ou a la demande du client) ?"""
    return str(invoice_generate if invoice_generate is not None else "False") not in (
        PRETIX_INVOICING_COMPATIBLE
    )


def invoicing_request(
    mode, operation_type, invoice_generate, order_has_invoice, partial_payment=False
):
    """Ce que la charge utile demande a Mobupay en matiere de facture.

    :param mode: reglage du fournisseur ('no' | 'yes' | 'yes_send')
    :param invoice_generate: reglage pretix « Generer des factures » de l'evenement
    :param order_has_invoice: la commande porte-t-elle deja une facture pretix ?
    :param partial_payment: le paiement ne couvre-t-il qu'une partie de la commande ?
    :return: (dict|None, raison|None). `None` quand AUCUNE facture ne doit etre
        demandee ; la raison dit pourquoi, pour la journaliser.

    Jamais deux factures pour une vente : si pretix facture deja, Mobupay n'en etablit
    pas, quel que soit le reglage. Le reglage est refuse a l'enregistrement, mais
    l'organisateur peut changer ses reglages de facturation APRES : on recontrole a
    chaque paiement.
    """
    if mode not in INVOICING_BY_MOBUPAY:
        return None, None
    if order_has_invoice:
        return None, "pretix_invoice_exists"
    if pretix_invoicing_conflict(invoice_generate):
        return None, "pretix_invoicing_active"
    if partial_payment:
        # Une facture du seul solde porterait une base imposable fausse.
        return None, "partial_payment"
    normalized = str(operation_type or "").strip().upper()
    request = {
        "enabled": True,
        "operationType": (
            normalized if normalized in OPERATION_TYPES else DEFAULT_OPERATION_TYPE
        ),
    }
    if mode == "yes_send":
        request["send"] = True
    return request, None
