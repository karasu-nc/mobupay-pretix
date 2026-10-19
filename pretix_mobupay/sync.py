"""Ce que Mobupay annonce, applique a un paiement pretix. Implementation UNIQUE.

Le webhook, la page de retour, la reprise periodique et la reprise d'une session au
depart du paiement passent tous par `apply_data()` : une seule fonction decide des
transitions, qu'elles viennent d'une notification signee ou d'une relecture de l'API.

Le webhook signe est la source de verite, mais il peut se perdre (pare-feu, coupure,
instance arretee au mauvais moment, poste de developpement). La relecture prend alors
le relais : au retour du client, puis par la tache periodique de pretix (au plus toutes
les cinq minutes) pour ce que personne n'a vu. Un paiement encaisse ne laisse jamais une
commande en attente.

Elle relit aussi les paiements que pretix a ANNULES ou que Mobupay a refuses tant que
leur page de paiement peut encore etre reglee : pretix annule un paiement quand le
client en relance un autre ou que la commande change, mais la page Mobupay deja ouverte
reste payable jusqu'a son expiration.

Ce module ne leve JAMAIS une erreur Mobupay vers ses appelants : une relecture qui
echoue doit laisser la page du client s'afficher. Seules remontent les erreurs qui
demandent de rejouer (`LockTimeoutException` de pretix, `RetryLater`).
"""

import json
import logging
import re
import time
from datetime import timedelta
from django.core.cache import cache
from django.db import transaction
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import OrderPayment, OrderRefund, Quota
from pretix.helpers import OF_SELF

from . import logic
from .client import (
    MobupayError,
    SignatureMissing,
    has_signature,
    verify_signature,
)

logger = logging.getLogger(__name__)

IDENTIFIER = "mobupay"
#: Identifiants d'evenements gardes par paiement, pour ignorer une livraison rejouee.
MAX_REMEMBERED_EVENTS = 20
#: La reprise periodique laisse d'abord au webhook le temps d'arriver, et ne remonte
#: pas indefiniment.
POLL_MIN_AGE = timedelta(minutes=2)
POLL_MAX_AGE = timedelta(days=7)
#: Budget d'une reprise : elle tourne dans la tache periodique de pretix, qu'une panne
#: de Mobupay ne doit pas retenir des minutes durant.
POLL_BATCH = 50
POLL_BUDGET_SECONDS = 60
POLL_MAX_NETWORK_ERRORS = 3
#: Au plus une redemande du secret de signature toutes les dix minutes, par evenement
#: et par environnement.
SECRET_REFETCH_INTERVAL = 600

OPEN_STATES = (OrderPayment.PAYMENT_STATE_CREATED, OrderPayment.PAYMENT_STATE_PENDING)
#: Paiements clos COTE PRETIX, dont la page Mobupay peut encore etre reglee.
CLOSED_STATES = (
    OrderPayment.PAYMENT_STATE_CANCELED,
    OrderPayment.PAYMENT_STATE_FAILED,
)
PAID_STATES = (
    OrderPayment.PAYMENT_STATE_CONFIRMED,
    OrderPayment.PAYMENT_STATE_REFUNDED,
)

#: `external_id()` : ORGANISATEUR-EVENEMENT-CODE-P-n. Les codes de commande pretix n'ont
#: pas de tiret, les slugs si : on lit depuis la fin. Le numero est borne : un
#: `int()` de plusieurs milliers de chiffres leve une erreur (requete forgee).
_GLOBAL_ID = re.compile(r"-([A-Z0-9]+)-P-(\d{1,9})$")


def external_id(obj):
    """Identifiant d'un paiement (ou d'un remboursement) unique dans l'instance.

    ORGANISATEUR-EVENEMENT-CODE-P-n : la forme de `global_id` des versions recentes de
    pretix, que la 2026.6 n'a pas encore. Il part en `externalId` et revient tel quel
    dans chaque webhook.
    """
    event = obj.order.event
    return "%s-%s-%s" % (event.organizer.slug.upper(), event.slug.upper(), obj.full_id)


class RetryLater(MobupayError):
    """L'evenement ne peut pas etre traite MAINTENANT (secret a redemander, capture pas
    encore vue...). Le webhook repond 503 pour que Mobupay rejoue plus tard, plutot que
    403 ou 200, apres lesquels il ne rejoue jamais."""


# ── Donnees du paiement ─────────────────────────────────────────────────────


def _locked(payment):
    return (
        OrderPayment.objects.select_for_update(of=OF_SELF)
        .select_related("order", "order__event")
        .get(pk=payment.pk)
    )


def update_info(payment, **changes):
    """Fusionne des cles dans `payment.info_data`, sous verrou.

    Le webhook et la page de retour peuvent ecrire en meme temps : relire sous verrou
    evite qu'une ecriture efface l'autre.
    """
    with transaction.atomic():
        locked = _locked(payment)
        info = locked.info_data
        info.update(changes)
        locked.info_data = info
        locked.save(update_fields=["info"])
    payment.info = locked.info
    return info


def record_session(payment, previous_payment_id, **changes):
    """Enregistre la session qui vient d'etre ouverte, si rien n'a bouge entre-temps.

    Entre la lecture du paiement et la reponse de Mobupay, un webhook a pu confirmer la
    session precedente. Ecraser alors sa reference perdrait le paiement REELLEMENT
    regle (un remboursement viserait la mauvaise session) et enverrait le client sur une
    seconde page payable.

    :return: True si la session est enregistree, False si le paiement a change.
    """
    with transaction.atomic():
        locked = _locked(payment)
        info = locked.info_data
        if (
            locked.state != OrderPayment.PAYMENT_STATE_CREATED
            or (info.get("paymentId") or "") != previous_payment_id
        ):
            return False
        info.update(changes)
        locked.info_data = info
        locked.save(update_fields=["info"])
    payment.info = locked.info
    return True


def mark_pending(payment):
    """Fait patienter le client : le paiement passe en attente de confirmation, sans
    RIEN confirmer. Seul un paiement encore ouvert peut l'etre."""
    with transaction.atomic():
        locked = _locked(payment)
        if locked.state != OrderPayment.PAYMENT_STATE_CREATED:
            return False
        locked.state = OrderPayment.PAYMENT_STATE_PENDING
        locked.save(update_fields=["state"])
    payment.state = locked.state
    return True


def remember_event(payment, event_id):
    with transaction.atomic():
        locked = _locked(payment)
        info = locked.info_data
        events = [e for e in info.get("events") or [] if e != event_id]
        info["events"] = (events + [event_id])[-MAX_REMEMBERED_EVENTS:]
        locked.info_data = info
        locked.save(update_fields=["info"])
    payment.info = locked.info


# ── Appliquer ce que Mobupay annonce ────────────────────────────────────────


def apply_data(payment, data, event_type=""):
    """Applique une donnee Mobupay (webhook ou relecture de l'API) au paiement pretix.

    :return: ce qui a ete fait, pour le journal technique et les tests.
    :raises LockTimeoutException: pretix n'a pas pu verrouiller l'evenement pour marquer
        la commande payee. Le webhook repond alors 503 pour que Mobupay rejoue.
    """
    data = data or {}
    transition = logic.transition_for(data, event_type)
    if transition == "refund":
        if event_type or data.get("refundId"):
            return _reflect_refund(payment, data)
        # Paiement RELU par la reprise : encaisse, puis rembourse chez Mobupay. En partie,
        # l'argent garde est un encaissement a enregistrer (le webhook du remboursement
        # le reflete ensuite) ; en totalite, il ne reste rien a confirmer.
        if logic.status_of(data) == "partially_refunded":
            transition = "done"
        else:
            transition = "refunded"

    status = logic.status_of(data, event_type)
    remote_id = logic.payment_id_of(data)

    with transaction.atomic():
        payment = _locked(payment)
        info = payment.info_data
        current_id = info.get("paymentId") or ""
        same_session = not remote_id or not current_id or remote_id == current_id

        if transition == "done":
            return _confirm(payment, info, data, status, remote_id, same_session)

        if not same_session:
            # Donnee d'une session precedente du meme paiement (expiree, abandonnee) :
            # elle ne decide rien pour la session en cours.
            logger.info(
                "Mobupay : statut « %s » d'une session precedente (%s) ignore pour %s.",
                status,
                remote_id,
                payment.full_id,
            )
            return "stale"

        if transition is None:
            logger.warning(
                "Mobupay : statut inconnu « %s » pour %s, aucune transition appliquée.",
                status,
                payment.full_id,
            )
            return "unknown"

        if status:
            info["status"] = status
        payment.info_data = info

        if transition == "refunded":
            return _refunded_before_confirmation(payment, remote_id)
        if transition == "waiting":
            payment.save(update_fields=["info"])
            return "waiting"
        if transition == "processing":
            if payment.state == OrderPayment.PAYMENT_STATE_CREATED:
                payment.state = OrderPayment.PAYMENT_STATE_PENDING
                payment.save(update_fields=["state", "info"])
                return "pending"
            payment.save(update_fields=["info"])
            return "ignored"
        if transition == "cancel":
            if payment.state in OPEN_STATES:
                payment.state = OrderPayment.PAYMENT_STATE_CANCELED
                payment.save(update_fields=["state", "info"])
                payment.order.log_action(
                    "pretix.event.order.payment.canceled",
                    {"local_id": payment.local_id, "provider": payment.provider},
                )
                return "canceled"
            payment.save(update_fields=["info"])
            return "ignored"
        # transition == "error"
        if payment.fail(info=info, log_data={"status": status, "paymentId": remote_id}):
            return "failed"
        return "ignored"


def _confirm(payment, info, data, status, remote_id, same_session):
    order = payment.order
    if payment.state in PAID_STATES:
        if same_session:
            return "already_confirmed"
        return _record_second_payment(payment, data, status, remote_id)

    if logic.amount_matches(data, payment.amount, order.event.currency) is False:
        # Le montant est fixe par nous a la creation de la session : un ecart signale
        # une anomalie, que personne ne doit valider sans la regarder.
        order.log_action(
            "pretix_mobupay.amount_mismatch",
            data={
                "local_id": payment.local_id,
                "paymentId": remote_id,
                "grossAmount": data.get("grossAmount"),
                "originalCurrency": data.get("originalCurrency"),
            },
        )
        logger.error(
            "Mobupay : montant annoncé différent pour %s (%s %s), paiement non confirmé.",
            payment.full_id,
            data.get("grossAmount"),
            data.get("originalCurrency"),
        )
        return "amount_mismatch"

    if remote_id:
        # Le paiement REELLEMENT regle fait foi, meme s'il vient d'une session
        # precedente que le client avait gardee ouverte.
        info["paymentId"] = remote_id
    if status:
        info["status"] = status
    payment.info_data = info
    payment.save(update_fields=["info"])
    try:
        payment.confirm()
    except Quota.QuotaExceededException:
        # Le paiement est enregistre comme confirme ; pretix laisse la commande non
        # payee (produit epuise, delai de paiement depasse) et l'organisateur decide.
        logger.info(
            "Mobupay : paiement %s confirmé, mais commande non validée.",
            payment.full_id,
        )
        return "confirmed_quota_exceeded"
    return "confirmed"


def _refunded_before_confirmation(payment, remote_id):
    """La reprise trouve un paiement encaisse puis rembourse EN TOTALITE chez Mobupay,
    avant que pretix l'ait jamais confirme : il n'y a rien a valider (confirmer
    enverrait les billets d'un paiement rendu). Le paiement est clos, et l'organisateur
    prevenu une fois."""
    if payment.state in OPEN_STATES:
        payment.state = OrderPayment.PAYMENT_STATE_CANCELED
        payment.save(update_fields=["state", "info"])
    else:
        payment.save(update_fields=["info"])
    payment.order.log_action(
        "pretix_mobupay.refunded_before_confirmation",
        data={"local_id": payment.local_id, "paymentId": remote_id},
    )
    return "refunded_before_confirmation"


def _record_second_payment(payment, data, status, remote_id):
    """Un second paiement Mobupay a abouti pour un paiement pretix deja confirme.

    Le client a regle deux sessions (deux onglets). L'argent est encaisse deux fois :
    on l'enregistre comme un paiement a part, que pretix montre comme un trop-percu et
    que l'organisateur peut rembourser en un clic. Le taire laisserait de l'argent
    encaisse sans trace dans pretix.
    """
    order = payment.order
    for other in order.payments.filter(provider=IDENTIFIER):
        if other.info_data.get("paymentId") == remote_id:
            return "already_recorded"

    currency = order.event.currency
    amount = None
    if logic.amount_matches(data, payment.amount, currency) is not False:
        amount = payment.amount
    elif str(data.get("originalCurrency") or "").upper() == currency.upper():
        amount = logic.from_minor_units(data.get("grossAmount"), currency)
    if amount is None:
        logger.error(
            "Mobupay : second paiement %s sur %s, montant illisible : rien enregistré.",
            remote_id,
            payment.full_id,
        )
        return "second_payment_unreadable"

    second = order.payments.create(
        state=OrderPayment.PAYMENT_STATE_CREATED,
        provider=IDENTIFIER,
        amount=amount,
        info=json.dumps(
            {
                "paymentId": remote_id,
                "status": status,
                "testmode": order.testmode,
                "secondOf": payment.full_id,
            },
            sort_keys=True,
        ),
    )
    order.log_action(
        "pretix_mobupay.second_payment",
        data={
            "local_id": second.local_id,
            "first_local_id": payment.local_id,
            "paymentId": remote_id,
        },
    )
    try:
        second.confirm(send_mail=False)
    except Quota.QuotaExceededException:
        pass
    return "second_payment"


def _reflect_refund(payment, data):
    """Reflete dans pretix un remboursement fait HORS de pretix (espace marchand).

    Un remboursement lance depuis pretix porte deja l'identifiant du remboursement
    Mobupay (`execute_refund`) : on le retrouve et on ne refait rien. Un remboursement
    lance ailleurs n'existe pas dans pretix : sans cette fonction, la commande resterait
    payee en totalite alors que l'argent est rendu.

    LA COURSE QUE LE VERROU FERME. Mobupay emet son webhook des le remboursement fait :
    il peut arriver AVANT que `execute_refund` ait enregistre l'identifiant, ne pas le
    voir, et creer un second remboursement. Les deux chemins verrouillent la ligne du
    paiement : celui qui arrive second attend que le premier ait valide.
    """
    refund = logic.refund_of(data)
    order = payment.order
    if refund is None:
        logger.info(
            "Mobupay : remboursement sans montant d'origine pour %s, rien créé.",
            payment.full_id,
        )
        return "refund_incomplete"
    currency = order.event.currency.upper()
    if refund["currency"] != currency:
        logger.error(
            "Mobupay : remboursement en %s sur un paiement en %s (%s), rien créé.",
            refund["currency"],
            currency,
            payment.full_id,
        )
        return "refund_currency_mismatch"
    amount = logic.from_minor_units(refund["amount_minor"], currency)

    with transaction.atomic():
        locked = _locked(payment)
        if locked.state not in PAID_STATES:
            # La capture n'est pas encore vue (webhook en retard ou perdu) : refleter
            # le remboursement maintenant le perdrait. Le webhook la rejouera.
            return "refund_unconfirmed"
        for known in locked.refunds.all():
            if known.info_data.get("refundId") != refund["refund_id"]:
                continue
            if known.state in (
                OrderRefund.REFUND_STATE_CREATED,
                OrderRefund.REFUND_STATE_TRANSIT,
            ):
                # Lance depuis pretix, accepte par Mobupay en differe : le voici fait.
                known.done()
                return "refund_done"
            return "refund_known"
        for pending in locked.refunds.filter(
            provider=IDENTIFIER,
            state__in=(
                OrderRefund.REFUND_STATE_CREATED,
                OrderRefund.REFUND_STATE_TRANSIT,
            ),
        ):
            if not pending.info_data.get("refundId") and pending.amount == amount:
                # Lance depuis pretix, mais la reponse de Mobupay s'est perdue (issue
                # incertaine) : c'est lui. On le conclut au lieu d'en creer un second.
                pending.info_data = dict(
                    pending.info_data,
                    refundId=refund["refund_id"],
                    status=logic.status_of(data) or "refunded",
                    uncertain=False,
                )
                pending.save(update_fields=["info"])
                pending.done()
                return "refund_adopted"
        locked.create_external_refund(
            amount=amount,
            info=json.dumps(
                {
                    "refundId": refund["refund_id"],
                    "status": logic.status_of(data) or "refunded",
                    "source": "mobupay",
                },
                sort_keys=True,
            ),
        )
    return "refund_external"


# ── Relecture : ne jamais dependre du seul webhook ──────────────────────────


def pollable(payment, moment=None):
    """Ce paiement merite-t-il d'etre relu ?

    Ouvert : oui. Clos cote pretix (annule, refuse) : tant que sa page Mobupay peut
    encore etre reglee.
    """
    info = payment.info_data
    if not info.get("paymentId"):
        return False
    if payment.state in OPEN_STATES:
        return True
    if payment.state in CLOSED_STATES:
        return logic.session_may_still_pay(info, payment.created, moment or now())
    return False


def poll(payment, min_interval=2, timeout=10):
    """Relit l'etat REEL du paiement aupres de Mobupay, et l'applique.

    `min_interval` etrangle les relectures d'un meme paiement (un client qui recharge
    sa page de retour ne doit pas marteler l'API).

    :return: ce qui a ete applique, "unreachable" si Mobupay n'a pas repondu, ou None
        s'il n'y avait rien a relire.
    """
    if not pollable(payment):
        return None
    if min_interval and not cache.add(
        "pretix_mobupay_poll_%s" % payment.pk, 1, min_interval
    ):
        return None
    provider = payment.payment_provider
    client = (
        provider.client(payment.order.testmode, timeout=timeout) if provider else None
    )
    if client is None:
        return None
    try:
        remote = client.get_payment(payment.info_data["paymentId"])
    except MobupayError as exc:
        logger.info("Mobupay : relecture impossible pour %s : %s", payment.full_id, exc)
        return "unreachable" if exc.is_network_error or exc.status >= 500 else None
    data = logic.payment_to_data(remote, external_id(payment))
    if not data.get("status"):
        return None
    return apply_data(payment, data)


@scopes_disabled()
def poll_pending(batch_size=POLL_BATCH, budget_seconds=POLL_BUDGET_SECONDS):
    """Rattrape les paiements dont personne ne regarde la page de retour.

    Bornee de tous cotes : on laisse d'abord au webhook le temps d'arriver (deux
    minutes), on ne remonte pas indefiniment (sept jours), et une reprise s'arrete au
    bout d'une minute, ou des que Mobupay ne repond plus. Les paiements jamais relus
    passent d'abord, puis les plus anciennement relus : aucun n'attend indefiniment
    derriere les autres.
    """
    moment = now()
    candidates = OrderPayment.objects.filter(
        provider=IDENTIFIER,
        state__in=OPEN_STATES + CLOSED_STATES,
        created__lt=moment - POLL_MIN_AGE,
        created__gt=moment - POLL_MAX_AGE,
        info__contains='"paymentId"',
    ).select_related("order", "order__event", "order__event__organizer")
    due = sorted(
        (p for p in candidates if pollable(p, moment)),
        key=lambda p: (p.info_data.get("polledAt") or "", p.created),
    )[:batch_size]

    started = time.monotonic()
    network_errors = 0
    done = 0
    for payment in due:
        if time.monotonic() - started > budget_seconds:
            logger.info(
                "Mobupay : budget de la reprise épuisé, suite au prochain passage."
            )
            break
        try:
            result = poll(payment, min_interval=0)
        except Exception:  # noqa: BLE001 -- un paiement ne doit pas bloquer les autres
            logger.exception("Mobupay : reprise en échec pour %s", payment.full_id)
            result = None
        update_info(payment, polledAt=now().isoformat())
        if result == "unreachable":
            network_errors += 1
            if network_errors >= POLL_MAX_NETWORK_ERRORS:
                logger.warning("Mobupay injoignable : reprise interrompue.")
                break
            continue
        if result is not None:
            logger.info("Mobupay : reprise de %s : %s", payment.full_id, result)
            done += 1
    return done


# ── Webhook ─────────────────────────────────────────────────────────────────


def find_payment(event, data):
    """Paiement pretix vise par une donnee Mobupay, ou `None`.

    `externalId` designe le paiement pretix (`external_id()`). Un second paiement
    enregistre a part (`_record_second_payment`) porte le meme `externalId` : on le
    retrouve par son identifiant Mobupay.
    """
    wanted = logic.external_id_of(data)
    match = _GLOBAL_ID.search(wanted)
    if not match:
        return None
    payment = (
        OrderPayment.objects.filter(
            order__event=event,
            order__code=match.group(1),
            local_id=int(match.group(2)),
            provider=IDENTIFIER,
        )
        .select_related("order", "order__event", "order__event__organizer")
        .first()
    )
    if payment is None or external_id(payment) != wanted:
        return None
    remote_id = logic.payment_id_of(data)
    if remote_id and payment.info_data.get("paymentId") != remote_id:
        for other in payment.order.payments.filter(provider=IDENTIFIER).exclude(
            pk=payment.pk
        ):
            if other.info_data.get("paymentId") == remote_id:
                return other
    return payment


def verify_event(provider, raw_body, headers, testmode, refetch=True):
    """Verifie la signature avec le secret de l'environnement de la commande.

    Si elle echoue, le secret a pu tourner cote Mobupay, ou n'avoir pas encore ete
    obtenu avec la cle enregistree : on le redemande UNE fois, puis on rejoue la
    verification. Seulement pour un paiement CONNU (`refetch`) : l'URL est publique, et
    une requete forgee ne doit ni declencher d'appel sortant, ni epuiser la garde
    anti-boucle au detriment des vrais webhooks.

    :raises RetryLater: le secret n'a pas pu etre redemande maintenant ; le vrai
        webhook doit etre rejoue plus tard, pas perdu.
    :raises MobupayError: signature invalide.
    """
    if not has_signature(headers):
        raise SignatureMissing("Signature Mobupay absente (ni V2 ni V1).")
    secret = provider.signing_secret(testmode)
    error = None
    if secret:
        try:
            return verify_signature(raw_body, headers, secret)
        except MobupayError as exc:
            error = exc
    if isinstance(error, SignatureMissing):
        raise error
    if not refetch or not provider.api_key(testmode):
        raise error or MobupayError("Aucun secret de signature Mobupay disponible.")
    if not _secret_refetch_allowed(provider, testmode):
        raise RetryLater("Secret de signature déjà redemandé récemment.")
    fresh = provider.refresh_signing_secret(testmode)
    if not fresh:
        raise RetryLater("Secret de signature indisponible (Mobupay injoignable).")
    if fresh == secret:
        raise error
    logger.info("Mobupay : secret de signature rafraîchi après un rejet.")
    return verify_signature(raw_body, headers, fresh)


def _secret_refetch_allowed(provider, testmode):
    """Au plus une redemande du secret toutes les dix minutes, par evenement et par
    environnement.

    La date est gardee dans les reglages de l'evenement, PAS dans le cache : sans Redis
    ni Memcached, le cache de pretix est un cache factice qui ne retient rien, et la
    garde ne garderait plus rien.
    """
    name = "secret_refetched_" + ("test" if testmode else "live")
    try:
        last = float(provider.settings.get(name) or 0)
    except (TypeError, ValueError):
        last = 0.0
    moment = time.time()
    if moment - last < SECRET_REFETCH_INTERVAL:
        return False
    provider.settings.set(name, repr(moment))
    return True


def handle_event(payment, event):
    """Applique un evenement webhook VERIFIE au paiement vise.

    :raises RetryLater: l'evenement doit etre rejoue plus tard (remboursement annonce
        avant que la capture soit vue).
    """
    data = event.get("data") or {}
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    if event_id and event_id in (payment.info_data.get("events") or []):
        return "duplicate"
    result = apply_data(payment, data, event_type)
    if result == "refund_unconfirmed":
        payment.refresh_from_db()
        if payment.info_data.get("status") != "refunded":
            # Retenu et acquitte, il serait perdu des que la capture arriverait.
            raise RetryLater("Remboursement annoncé avant la capture.")
    payment.order.log_action(
        "pretix_mobupay.event",
        data={
            "id": event_id,
            "type": event_type,
            "status": logic.status_of(data, event_type),
            "paymentId": logic.payment_id_of(data),
            "local_id": payment.local_id,
            "result": result,
        },
    )
    if event_id:
        remember_event(payment, event_id)
    return result
