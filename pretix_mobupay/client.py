"""Client HTTP minimal de l'API Mobupay, et verification de signature des webhooks.

pretix embarque `requests` : aucune dependance a ajouter.

La verification de signature reproduit exactement le schema du SDK PHP `Webhook` et du
module Odoo :

  - V2 (recommande, ANTI-REJEU) : `X-Mobupay-Signature-V2` =
    HMAC-SHA256("{X-Mobupay-Timestamp}.{corps_brut}", secret). Le timestamp etant
    signe, une livraison interceptee ne peut pas etre rejouee plus tard.
  - V1 (historique) : `X-Mobupay-Signature` = HMAC-SHA256(corps_brut, secret).

Deux points sur lesquels il ne faut RIEN improviser :

  1. Le corps doit etre le corps BRUT (`request.body`), jamais re-serialise. Un
     `json.dumps()` du dictionnaire decode change les espaces et l'ordre des cles,
     donc l'empreinte, et tous les webhooks seraient rejetes.
  2. La comparaison passe par `hmac.compare_digest`, jamais par `==`. Une comparaison
     naive fuit la signature attendue par son temps d'execution.

Les messages d'erreur sont en francais, comme ceux que l'API renvoie elle-meme : ils
remontent tels quels dans le journal de la commande et dans l'administration.
"""

import hashlib
import hmac
import json
import requests
import time
import urllib3
from urllib.parse import quote

DEFAULT_API_BASE = "https://api.mobupay.nc"
DEFAULT_TIMEOUT = 30
#: Fenetre de fraicheur du timestamp signe, en secondes.
SIGNATURE_TOLERANCE = 300


class MobupayError(Exception):
    """Erreur d'appel a l'API Mobupay, ou webhook refuse.

    `code` porte le code d'erreur Mobupay quand la reponse en contient un : c'est lui
    qu'on teste pour distinguer un refus de FACTURATION d'un refus de paiement, jamais
    le message, qui est traduit et reformule. `status` vaut 0 quand Mobupay n'a pas
    repondu du tout (reseau, delai).
    """

    def __init__(self, message, code="", status=0, body=None):
        super().__init__(message)
        self.code = code or ""
        self.status = status
        self.body = body if isinstance(body, dict) else {}

    @property
    def is_invoicing_error(self):
        return bool(self.code) and (
            self.code.startswith("INVOICING") or self.code.startswith("BILLING")
        )

    @property
    def is_auth_error(self):
        return self.status in (401, 403)

    @property
    def is_network_error(self):
        return self.status == 0


class SignatureMissing(MobupayError):
    """La requete ne porte aucune signature : ce n'est pas Mobupay qui l'envoie, inutile
    de redemander le secret pour la verifier."""


class MobupayClient:
    """Les cinq appels dont le plugin a besoin, et rien d'autre."""

    def __init__(
        self,
        api_key,
        api_base=None,
        timeout=DEFAULT_TIMEOUT,
        user_agent="Mobupay-pretix",
    ):
        if not api_key:
            raise ValueError("Clé API Mobupay manquante.")
        self.api_key = api_key.strip()
        self.api_base = (api_base or DEFAULT_API_BASE).strip().rstrip("/")
        self.timeout = timeout
        self.user_agent = user_agent

    def request(
        self, method, endpoint, payload=None, idempotency_key=None, timeout=None
    ):
        """Appelle l'API Mobupay et rend le corps decode."""
        headers = {
            "Authorization": "Bearer %s" % self.api_key,
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        try:
            response = requests.request(
                method,
                self.api_base + endpoint,
                json=payload,
                headers=headers,
                timeout=timeout or self.timeout,
            )
        except (
            requests.exceptions.RequestException,
            urllib3.exceptions.HTTPError,
        ) as exc:
            # pretix bloque les adresses privees (protection SSRF) en levant une erreur
            # urllib3, que `requests` laisse passer telle quelle : sans elle, une base
            # d'API mal reglee deviendrait une page d'erreur.
            raise MobupayError("Mobupay injoignable : %s" % exc)

        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}

        if response.status_code >= 400:
            raise MobupayError(
                error_message(body, response.status_code),
                code=str(body.get("code") or ""),
                status=response.status_code,
                body=body,
            )
        return body

    def create_session(self, payload, idempotency_key, timeout=None):
        """`POST /api/v1/payments/sessions` : `{paymentId, sessionId, checkoutUrl, ...}`."""
        return self.request(
            "POST",
            "/api/v1/payments/sessions",
            payload,
            idempotency_key=idempotency_key,
            timeout=timeout,
        )

    def get_payment(self, payment_id, timeout=None):
        """Le paiement tel que Mobupay le connait : la source de verite."""
        return self.request(
            "GET",
            "/api/v1/payments/%s" % quote(str(payment_id), safe=""),
            timeout=timeout,
        )

    def refund(self, payment_id, amount_minor=None, reason=None, idempotency_key=None):
        """Rembourse tout ou partie d'un paiement.

        ATTENTION AU NOM DU CHAMP. L'API attend `amountCents`, DANS LA DEVISE D'ORIGINE
        du paiement (des francs en XPF, des centimes en EUR). Un champ `amount` est
        ignore en silence, et l'API execute alors un remboursement TOTAL (defaut
        constate en recette le 2026-08-24 sur le SDK PHP).
        """
        body = {}
        if amount_minor is not None:
            body["amountCents"] = int(amount_minor)
        if reason:
            body["reason"] = str(reason)[:255]
        return self.request(
            "POST",
            "/api/v1/payments/%s/refund" % quote(str(payment_id), safe=""),
            body,
            idempotency_key=idempotency_key,
        )

    def signing_secret(self, timeout=None):
        """Le secret de signature des webhooks (`whsec_...`), obtenu avec la seule cle.

        L'appel sert deux choses d'un coup : il pose le secret, et il PROUVE que la cle
        est valide.
        """
        body = self.request("GET", "/api/v1/webhooks/signing-secret", timeout=timeout)
        return str(body.get("webhookSecret") or "")

    def billing_settings(self, timeout=None):
        """Etat du module Facturation du marchand."""
        return self.request("GET", "/api/v1/billing/settings", timeout=timeout)


def error_message(body, status):
    """Message d'erreur qui NOMME le champ fautif.

    L'API repond « La requête est invalide. » avec, a cote, un tableau `fields` qui dit
    precisement quel champ pose probleme et pourquoi. Ne remonter que le message general
    laisse l'organisateur devant un mur (constate en recette Odoo le 2026-08-26 : une
    commande en USD echouait sans qu'on puisse deviner que Mobupay n'accepte que l'EUR
    et le XPF).
    """
    message = body.get("message") or "Appel Mobupay en échec (HTTP %s)" % status
    details = []
    for item in body.get("fields") or []:
        if not isinstance(item, dict):
            continue
        field = item.get("field") or ""
        detail = item.get("message") or ""
        details.append("%s : %s" % (field, detail) if field else detail)
    if details:
        return "%s (%s)" % (message, " ; ".join(details[:5]))
    return message


def verify_signature(
    raw_body, headers, secret, tolerance=SIGNATURE_TOLERANCE, now=None
):
    """Verifie la signature d'un webhook et rend l'evenement decode.

    :param raw_body: corps BRUT de la requete, en octets ou en texte. Jamais un
        dictionnaire re-serialise.
    :param headers: en-tetes de la requete (cles insensibles a la casse).
    :raises MobupayError: secret manquant, signature absente ou invalide, horodatage
        hors fenetre, corps illisible.
    """
    if not secret:
        raise MobupayError("Secret de signature Mobupay manquant.")

    body_bytes = (
        raw_body if isinstance(raw_body, bytes) else (raw_body or "").encode("utf-8")
    )
    lowered = {str(key).lower(): value for key, value in (headers or {}).items()}

    signature_v2 = str(lowered.get("x-mobupay-signature-v2") or "")
    timestamp = str(lowered.get("x-mobupay-timestamp") or "")

    if signature_v2 and timestamp:
        try:
            age = abs(int(now if now is not None else time.time()) - int(timestamp))
        except (TypeError, ValueError):
            raise MobupayError("Webhook Mobupay rejeté : horodatage illisible.")
        if age > tolerance:
            raise MobupayError(
                "Webhook Mobupay rejeté : horodatage hors fenêtre de tolérance (%ss)."
                % age
            )
        signed = timestamp.encode("utf-8") + b"." + body_bytes
        expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        if not _same_signature(expected, signature_v2):
            raise MobupayError("Signature Mobupay (V2) invalide.")
        return _decode(body_bytes)

    # Repli V1, garde comme le SDK PHP et le module Odoo pour un serveur qui n'enverrait
    # pas encore la V2. Sans horodatage signe, une livraison interceptee peut etre
    # rejouee : sans effet ici, chaque transition ne s'appliquant qu'une fois.
    signature_v1 = str(lowered.get("x-mobupay-signature") or "")
    if not signature_v1:
        raise SignatureMissing("Signature Mobupay absente (ni V2 ni V1).")
    expected = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    if not _same_signature(expected, signature_v1):
        raise MobupayError("Signature Mobupay (V1) invalide.")
    return _decode(body_bytes)


def has_signature(headers):
    """La requete porte-t-elle une signature Mobupay (V2 ou V1) ?"""
    names = {str(key).lower() for key in (headers or {}).keys()}
    return bool(names & {"x-mobupay-signature-v2", "x-mobupay-signature"})


def _same_signature(expected, received):
    """Comparaison a temps constant. Une signature hors ASCII est fausse, pas une erreur :
    `compare_digest` leverait une exception sur une chaine non ASCII forgee."""
    try:
        received = received.encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), received)


def sign(raw_body, secret, timestamp=None):
    """En-tetes signes V2 pour un corps donne (simulateur et tests)."""
    timestamp = str(int(timestamp if timestamp is not None else time.time()))
    body_bytes = (
        raw_body if isinstance(raw_body, bytes) else (raw_body or "").encode("utf-8")
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("utf-8") + b"." + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return {"X-Mobupay-Timestamp": timestamp, "X-Mobupay-Signature-V2": signature}


def _decode(body_bytes):
    try:
        event = json.loads(body_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise MobupayError("Corps de webhook Mobupay illisible (JSON invalide).")
    if not isinstance(event, dict):
        raise MobupayError("Corps de webhook Mobupay illisible (objet attendu).")
    return event
