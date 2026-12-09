"""Fournisseur de paiement Mobupay pour pretix.

Modele par redirection : le client paie sur la page hebergee de Mobupay, les donnees de
carte ne transitent jamais par le serveur de l'organisateur. La commande est confirmee
par le webhook signe, et a defaut par la relecture du paiement (retour du client,
reprise periodique) : voir `sync`.

DEUX CLES, UNE PAR ENVIRONNEMENT. pretix a son propre mode test, par evenement, et
marque chaque commande passee pendant ce mode (`order.testmode`). La cle `sk_test_`
sert aux commandes de test, la cle `sk_live_` aux commandes reelles, sans bascule
manuelle : une commande reelle ne part jamais avec une cle de test (rien ne serait
encaisse), une commande de test jamais avec une cle de production (elle serait encaissee
pour de vrai). Le secret de signature des webhooks est recupere tout seul, avec chaque
cle.

CE QUI EST OBTENU AVEC UNE CLE LUI RESTE LIE. Le secret de signature et le resultat de
verification sont gardes avec l'empreinte de la cle qui les a obtenus, et ne valent
que pour la cle ENREGISTREE. Sans ce lien, un formulaire de reglages rejete (la cle
saisie n'est pas enregistree) laissait derriere lui le secret d'un autre compte : celui
qui l'avait provoque pouvait signer de faux webhooks et marquer des commandes payees
(relecture independante du 2026-10-20). La base de l'API est un reglage de l'instance,
pour la meme raison (`configured_api_base`).
"""

import logging
from collections import OrderedDict
from django import forms
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.template.loader import get_template
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.timezone import now
from django.utils.translation import gettext, gettext_lazy as _, pgettext
from i18nfield.forms import I18nFormField, I18nTextInput
from i18nfield.strings import LazyI18nString
from pretix import __version__ as pretix_version
from pretix.base.forms import SECRET_REDACTED, SecretKeySettingsField
from pretix.base.models import OrderPayment, OrderRefund
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.base.services.locking import LockTimeoutException
from pretix.base.views.redirect import safelink
from pretix.helpers import OF_SELF
from pretix.multidomain.urlreverse import build_absolute_uri

from . import __version__, logic, order_builder, platform, sync
from .client import DEFAULT_API_BASE, MobupayClient, MobupayError
from .order_payload import to_minor_units

logger = logging.getLogger(__name__)

USER_AGENT = "Mobupay-pretix/%s (pretix %s)" % (__version__, pretix_version)
#: Etiquette des URL de retour (`Order.tagged_secret`), et de l'empreinte des cles
#: d'idempotence.
RETURN_TAG = "plugins:pretix_mobupay"
IDEMPOTENCY_TAG = "plugins:pretix_mobupay:idempotency"
#: Delais d'appel. Le client attend devant son ecran : rien ne doit durer 30 s.
SESSION_TIMEOUT = 20
READ_TIMEOUT = 10
#: Reponse de `_resume_session` : la session precedente est morte, il en faut une autre.
_NEW_SESSION = object()
ALERT_CSS = {
    "success": "success",
    "info": "info",
    "warning": "warning",
    "error": "danger",
}


NO_STORE_MESSAGE = _(
    "No Mobupay store has been assigned to this organizer yet: Mobupay is not offered "
    "to your customers. Contact the team running this pretix instance."
)


def _store_label(store):
    """Code (a defaut identifiant) de la boutique renvoyee par Mobupay, ou ""."""
    if not isinstance(store, dict):
        return ""
    return str(store.get("code") or store.get("id") or "").strip()


def _store_id(store):
    """Identifiant (`sto_…`) de la boutique renvoyee par Mobupay, ou ""."""
    if not isinstance(store, dict):
        return ""
    return str(store.get("id") or "").strip()


def configured_api_base():
    """Base de l'API Mobupay : reglage de l'INSTANCE, jamais de l'evenement.

    Elle vient de pretix.cfg (section `[mobupay]`, cle `api_base`) ou de la variable
    `PRETIX_MOBUPAY_API_BASE`, que seul l'administrateur du serveur controle. Reglable
    par evenement, elle permettait a quiconque peut modifier les moyens de paiement
    d'envoyer les cles enregistrees, pourtant masquees, vers son propre serveur.
    """
    value = django_settings.CONFIG_FILE.get(
        "mobupay", "api_base", fallback=DEFAULT_API_BASE
    )
    return (value or "").strip() or DEFAULT_API_BASE


def key_fingerprint(key):
    """Empreinte d'une cle, pour lui lier ce qu'on a obtenu avec. HMAC avec le secret de
    l'instance : l'empreinte ne permet pas de retrouver la cle."""
    return salted_hmac(
        "pretix_mobupay.key", (key or "").strip(), algorithm="sha256"
    ).hexdigest()[:16]


class Mobupay(BasePaymentProvider):
    identifier = "mobupay"
    verbose_name = _("Mobupay")
    abort_pending_allowed = False
    execute_payment_needs_user = True

    @property
    def public_name(self):
        name = self.settings.get("public_name", as_type=LazyI18nString)
        text = str(name).strip() if name else ""
        # Contexte propre : « Credit card » existe dans le catalogue de pretix, qui
        # l'emporte sur celui des plugins et le traduit « Carte de crédit ».
        return text or pgettext("mobupay", "Credit card")

    # ── Cles, client, secret de signature ──────────────────────────────────

    def api_key(self, testmode):
        """Cle de l'environnement de la commande, ou "" si elle manque.

        Garde-fou : une cle de l'AUTRE environnement n'est jamais utilisee, meme posee
        hors du formulaire (API de pretix, copie d'evenement, base modifiee a la main).
        """
        name = "api_key_test" if testmode else "api_key_live"
        key = self.configured_key(testmode)
        if key and not logic.key_matches_mode(key, testmode):
            logger.error(
                "Mobupay : la clé enregistrée en %s n'est pas une clé de cet "
                "environnement, elle n'est pas utilisée (événement %s).",
                name,
                self.event.slug,
            )
            return ""
        return key

    @property
    def platform_mode(self):
        """Cle de l'instance configuree : voir `platform`."""
        return platform.enabled()

    def configured_key(self, testmode):
        """Cle enregistree pour cet environnement, sans controle : celle de l'instance
        en mode plateforme (les cles de l'evenement sont alors ignorees), sinon celle
        de l'evenement."""
        if self.platform_mode:
            return platform.instance_key(testmode)
        env = "test" if testmode else "live"
        return (self.settings.get("api_key_" + env) or "").strip()

    def store(self):
        """Boutique Mobupay de l'evenement : en mode plateforme, celle attribuee par
        l'equipe de l'instance ("" si aucune) ; sinon le reglage de l'evenement."""
        if self.platform_mode:
            return platform.event_store(self.event)
        return (self.settings.get("store_id") or "").strip()

    def ready(self, testmode):
        """Peut-on encaisser dans cet environnement ? Une cle, et en mode plateforme
        une boutique : sans elle, jamais de repli sur la boutique par defaut."""
        if not self.api_key(testmode):
            return False
        return bool(self.store()) or not self.platform_mode

    def client(self, testmode, timeout=None):
        key = self.api_key(testmode)
        if not key:
            return None
        return self._client_for(key, timeout)

    @staticmethod
    def _client_for(key, timeout=None):
        return MobupayClient(
            key,
            api_base=configured_api_base(),
            timeout=timeout or SESSION_TIMEOUT,
            user_agent=USER_AGENT,
        )

    @staticmethod
    def _secret_setting(testmode):
        return "webhook_secret_test" if testmode else "webhook_secret_live"

    def signing_secret(self, testmode):
        """Secret de signature de l'environnement, s'il a ete obtenu avec la cle
        ENREGISTREE. Obtenu avec une autre cle (formulaire rejete, cle changee depuis),
        il ne vaut rien : on le redemandera avec la bonne."""
        key = self.api_key(testmode)
        if not key:
            return ""
        fingerprint = key_fingerprint(key)
        name = self._secret_setting(testmode)
        for slot in (name, name + "_pending"):
            secret = self.settings.get(slot)
            if secret and self.settings.get(slot + "_key") == fingerprint:
                return secret
        return ""

    def _store_secret(self, testmode, key, secret):
        """Range le secret avec l'empreinte de sa cle.

        Obtenu avec une cle qui n'est pas (encore) enregistree, celle d'un formulaire en
        cours de validation, il va dans un emplacement d'attente : il ne vaudra que si
        cette cle est enregistree, et n'ecrase jamais le secret de la cle en place.
        """
        stored_key = self.configured_key(testmode)
        slot = self._secret_setting(testmode)
        if key.strip() != stored_key:
            slot += "_pending"
        self.settings.set(slot, secret)
        self.settings.set(slot + "_key", key_fingerprint(key))

    def refresh_signing_secret(self, testmode):
        """Redemande le secret de signature a Mobupay, avec la cle enregistree."""
        key = self.api_key(testmode)
        if not key:
            return ""
        try:
            secret = self._client_for(key, READ_TIMEOUT).signing_secret()
        except MobupayError as exc:
            logger.warning(
                "Mobupay : récupération du secret de signature en échec : %s", exc
            )
            return ""
        if secret:
            self._store_secret(testmode, key, secret)
        return secret

    def check_key(self, testmode, key=None):
        """Verifie une cle aupres de Mobupay et recupere son secret de signature.

        L'appel sert deux choses d'un coup : il obtient le secret, et il PROUVE que la
        cle est valide. Secret et resultat sont gardes avec l'empreinte de la cle : ils
        ne servent que si c'est bien elle qui est enregistree.

        :return: `{'status': 'ok'|'missing'|'wrong_environment'|'refused'|'unreachable'
            |'no_secret', 'message', 'checked_at', 'key'}`
        """
        env = "test" if testmode else "live"
        if key is None:
            key = self.configured_key(testmode)
        result = {"status": "missing", "message": "", "checked_at": now().isoformat()}
        if key:
            result["key"] = key_fingerprint(key)
        if key and not logic.key_matches_mode(key, testmode):
            result["status"] = "wrong_environment"
        elif key:
            try:
                secret = self._client_for(key, READ_TIMEOUT).signing_secret()
            except MobupayError as exc:
                result["status"] = "refused" if exc.is_auth_error else "unreachable"
                result["message"] = str(exc)
            else:
                if secret:
                    self._store_secret(testmode, key, secret)
                    result["status"] = "ok"
                else:
                    result["status"] = "no_secret"
        self.settings.set("check_" + env, result)
        return result

    def stored_check(self, testmode):
        """Resultat de la derniere verification de la cle ENREGISTREE, ou None."""
        env = "test" if testmode else "live"
        key = self.configured_key(testmode)
        if not key:
            return {"status": "missing"}
        stored = self.settings.get("check_" + env, as_type=dict) or {}
        if stored.get("key") != key_fingerprint(key):
            return None
        return stored

    # ── Reglages ────────────────────────────────────────────────────────────

    @property
    def settings_form_fields(self):
        base = OrderedDict(super().settings_form_fields)
        fields = OrderedDict([("_enabled", base.pop("_enabled"))])
        fields["api_key_live"] = SecretKeySettingsField(
            label=_("Live API key"),
            help_text=_(
                "Your sk_live_… key, from your Mobupay merchant area (Developers, API "
                "keys). Used for real orders. The webhook signing secret is fetched "
                "automatically: there is nothing else to enter."
            ),
            required=False,
            validators=[_key_validator("live")],
        )
        fields["api_key_test"] = SecretKeySettingsField(
            label=_("Test API key"),
            help_text=_(
                "Your sk_test_… key. Used automatically for orders placed while the "
                "shop is in test mode: no real payment is collected."
            ),
            required=False,
            validators=[_key_validator("test")],
        )
        fields["public_name"] = I18nFormField(
            label=_("Payment method name"),
            help_text=_("Shown to your customers. Leave empty to use “Credit card”."),
            required=False,
            widget=I18nTextInput,
        )
        fields["send_order_details"] = forms.BooleanField(
            label=_("Send order details"),
            help_text=_(
                "Products, taxes and fees are sent to Mobupay: your customers see a "
                "summary of their order on the payment page, and Mobupay invoices list "
                "every line."
            ),
            required=False,
        )
        fields["send_customer_details"] = forms.BooleanField(
            label=_("Send customer details"),
            help_text=_(
                "Name, invoice address, email address and phone number, as entered "
                "during checkout. Required for an invoice to carry the mandatory "
                "information."
            ),
            required=False,
        )
        fields["invoicing"] = forms.ChoiceField(
            label=_("Who issues invoices"),
            choices=(
                ("no", _("pretix issues my invoices (Mobupay issues none)")),
                ("yes", _("Mobupay issues an invoice for each payment")),
                (
                    "yes_send",
                    _("Mobupay issues the invoice and sends it to the customer"),
                ),
            ),
            help_text=_(
                "A sale never carries two invoices. Choose Mobupay only if pretix does "
                "not generate invoices for this event by itself. The Invoicing module "
                "must then be enabled in your Mobupay merchant area."
            ),
            required=False,
        )
        fields["operation_type"] = forms.ChoiceField(
            label=_("Type of transaction"),
            choices=(
                ("SERVICES", _("Provision of services")),
                ("GOODS", _("Delivery of goods")),
                ("MIXED", _("Both")),
            ),
            help_text=_(
                "Mandatory information on Mobupay invoices. Admission to an event is a "
                "provision of services."
            ),
            required=False,
        )
        fields.update(base)
        if self.platform_mode:
            # Cle de l'instance, boutique attribuee par l'equipe de l'instance : rien
            # a saisir ici, et rien que l'organisateur puisse detourner.
            del fields["api_key_live"], fields["api_key_test"]
            return fields
        fields["store_id"] = forms.CharField(
            label=_("Mobupay store"),
            help_text=_(
                "Code of the Mobupay store to attach these payments to (for example "
                "PAITA). Only needed if the same API key is used by several shops."
            ),
            required=False,
        )
        return fields

    def settings_form_clean(self, cleaned_data):
        """Refuse ce qui ne marcherait pas, et verifie les cles aupres de Mobupay.

        pretix n'appelle cette methode que si le moyen de paiement est active. Une API
        momentanement injoignable ne bloque JAMAIS l'enregistrement : le resultat est
        affiche sous le formulaire, et « Vérifier la connexion » rejoue le controle.
        """
        prefix = self.settings.get_prefix()
        errors = {}
        if not self._currency_supported():
            errors[prefix + "_enabled"] = _(
                "Mobupay only collects payments in EUR and XPF, and this event uses "
                "%(currency)s."
            ) % {"currency": self.event.currency}
        if cleaned_data.get(
            prefix + "invoicing"
        ) in logic.INVOICING_BY_MOBUPAY and logic.pretix_invoicing_conflict(
            self.event.settings.get("invoice_generate")
        ):
            errors[prefix + "invoicing"] = _(
                "pretix already issues invoices for this event (Settings, Invoicing, "
                "“Generate invoices”). Mobupay cannot issue a second one for the same "
                "sale: set that option to “Do not generate invoices” or “Only manually "
                "in admin panel”, or let pretix issue your invoices."
            )
        if self.platform_mode:
            if errors:
                raise ValidationError(errors)
            # Premiere activation : recupere le secret de signature avec la cle de
            # l'instance. Un echec ne bloque pas l'enregistrement (voir plus haut).
            for testmode in (False, True):
                if self.configured_key(testmode) and not self.stored_check(testmode):
                    self.check_key(testmode)
            return cleaned_data
        keys = {
            env: self._submitted_key(cleaned_data, prefix + "api_key_" + env, env)
            for env in ("live", "test")
        }
        if not keys["live"] and not keys["test"]:
            errors[prefix + "api_key_live"] = _(
                "Enter at least one API key: your live key to collect payments, your "
                "test key to try your shop in test mode."
            )
        if errors:
            raise ValidationError(errors)

        # Les cles ne partent que vers l'API de l'instance. Ce que l'appel rapporte est
        # lie a la cle qui l'a obtenu : sans effet si le formulaire n'est pas enregistre.
        for env, key in keys.items():
            if not key or logic.key_environment(key) != env:
                continue  # le format est signale par le validateur du champ
            result = self.check_key(env == "test", key=key)
            if result["status"] == "refused":
                errors[prefix + "api_key_" + env] = _(
                    "Mobupay refused this key. Check that you copied it entirely and "
                    "that it has not been revoked."
                )
        if errors:
            raise ValidationError(errors)
        return cleaned_data

    def _submitted_key(self, cleaned_data, field, env):
        value = cleaned_data.get(field)
        if value is None or value == SECRET_REDACTED:
            value = self.settings.get("api_key_" + env)
        return (value or "").strip()

    def settings_content_render(self, request):
        checks = []
        for testmode in (False, True):
            level, message = describe_check(testmode, self.stored_check(testmode))
            checks.append({"css": ALERT_CSS[level], "message": message})
        invoicing = self.settings.get("invoicing") in logic.INVOICING_BY_MOBUPAY
        template = get_template("pretix_mobupay/settings_content.html")
        return template.render(
            {
                "request": request,
                "platform_mode": self.platform_mode,
                "store": self.store(),
                "store_url": self._store_admin_url(request),
                "currency": self.event.currency,
                "currency_supported": self._currency_supported(),
                "checks": checks,
                "webhook_url": self.webhook_url(),
                "url_warning": url_warning(self.webhook_url()),
                "invoicing_conflict": invoicing
                and logic.pretix_invoicing_conflict(
                    self.event.settings.get("invoice_generate")
                ),
                "verify_url": reverse(
                    "plugins:pretix_mobupay:verify",
                    kwargs={
                        "organizer": self.event.organizer.slug,
                        "event": self.event.slug,
                    },
                ),
            }
        )

    def _store_admin_url(self, request):
        """Page d'attribution de la boutique, pour l'equipe de l'instance seulement."""
        user = getattr(request, "user", None)
        if not (
            self.platform_mode
            and user is not None
            and user.is_authenticated
            and user.has_active_staff_session(request.session.session_key)
        ):
            return ""
        return reverse(
            "plugins:pretix_mobupay:store",
            kwargs={"organizer": self.event.organizer.slug},
        )

    def verify_connection(self):
        """Le bouton « Vérifier la connexion » : cles, adresse publique, facturation.

        :return: liste de (niveau, message) a afficher, un par sujet.
        """
        report = []
        if not self._currency_supported():
            report.append(
                (
                    "error",
                    gettext(
                        "Mobupay only collects payments in EUR and XPF, and this event "
                        "uses %(currency)s."
                    )
                    % {"currency": self.event.currency},
                )
            )
        for testmode in (False, True):
            report.append(describe_check(testmode, self.check_key(testmode)))
        if self.platform_mode:
            report.append(self._store_state())
        warning = url_warning(self.webhook_url())
        if warning:
            report.append(("warning", warning))
        if self.settings.get("invoicing") in logic.INVOICING_BY_MOBUPAY:
            report.append(self._billing_state())
        return report

    def _store_state(self):
        store = self.store()
        if not store:
            return ("error", str(NO_STORE_MESSAGE))
        return (
            "success",
            gettext("Payments are collected on the Mobupay store %(store)s.")
            % {"store": store},
        )

    def _billing_state(self):
        """Etat du module Facturation Mobupay, en UN message (regle des connecteurs :
        jamais « actif » d'un cote et « suspendu » de l'autre)."""
        testmode = not self.api_key(False)
        client = self.client(testmode, timeout=READ_TIMEOUT)
        if client is None:
            return ("warning", gettext("Invoicing: no API key to check it with."))
        try:
            body = client.billing_settings() or {}
        except MobupayError as exc:
            if exc.is_auth_error:
                return (
                    "warning",
                    gettext(
                        "Invoicing: your API key is not allowed to read the invoicing "
                        "settings, its state cannot be checked."
                    ),
                )
            return (
                "warning",
                gettext("Invoicing: state unavailable (%(error)s).") % {"error": exc},
            )
        state = body.get("moduleState") or (
            "ouverte" if body.get("enabled") else "a_activer"
        )
        missing = [
            str(m.get("label") or m.get("field"))
            for m in ((body.get("completeness") or {}).get("missing") or [])
            if isinstance(m, dict)
        ]
        if state == "a_activer":
            return (
                "warning",
                gettext(
                    "Invoicing: the Mobupay Invoicing module is not enabled, no invoice "
                    "will be issued. Enable it in your Mobupay merchant area."
                ),
            )
        if state in ("attente_carte", "attente_premier_paiement"):
            return (
                "warning",
                gettext(
                    "Invoicing: the Mobupay Invoicing module is waiting for its first "
                    "payment, no invoice will be issued until then."
                ),
            )
        if state == "suspendu_impaye":
            return (
                "warning",
                gettext(
                    "Invoicing: the Mobupay Invoicing module is suspended because of an "
                    "unpaid instalment, no invoice will be issued until it is paid."
                ),
            )
        if missing:
            return (
                "warning",
                gettext(
                    "Invoicing: the Mobupay Invoicing module is active, but mandatory "
                    "information is missing: %(missing)s. Invoices will remain drafts."
                )
                % {"missing": ", ".join(missing[:5])},
            )
        return (
            "success",
            gettext(
                "Invoicing: the Mobupay Invoicing module is active, invoices will be issued."
            ),
        )

    # ── Disponibilite ───────────────────────────────────────────────────────

    def _currency_supported(self):
        return self.event.currency.upper() in logic.SUPPORTED_CURRENCIES

    def is_allowed(self, request, total=None):
        return (
            super().is_allowed(request, total)
            and self._currency_supported()
            and self.ready(self.event.testmode)
        )

    def order_change_allowed(self, order, request=None):
        return (
            super().order_change_allowed(order, request=request)
            and self._currency_supported()
            and self.ready(order.testmode)
        )

    @property
    def test_mode_message(self):
        if self.api_key(testmode=True):
            return _(
                "Mobupay is in test mode: use a test card, no real payment will be "
                "collected."
            )
        return None

    # ── Parcours du client ──────────────────────────────────────────────────

    def payment_form_render(self, request, total=None, order=None):
        template = get_template("pretix_mobupay/checkout_payment_form.html")
        return template.render({"request": request, "provider": self})

    def checkout_confirm_render(self, request, order=None, info_data=None):
        template = get_template("pretix_mobupay/checkout_payment_confirm.html")
        return template.render({"request": request, "provider": self})

    def checkout_prepare(self, request, cart):
        return True

    def payment_prepare(self, request, payment):
        return True

    def payment_is_valid_session(self, request):
        return True

    def return_url(self, payment):
        return build_absolute_uri(
            self.event,
            "plugins:pretix_mobupay:return",
            kwargs={
                "order": payment.order.code,
                "hash": payment.order.tagged_secret(RETURN_TAG),
                "payment": payment.pk,
            },
        )

    def webhook_url(self):
        return build_absolute_uri(self.event, "plugins:pretix_mobupay:webhook")

    def execute_payment(self, request, payment):
        """Ouvre la session Mobupay et renvoie le client vers la page hebergee.

        pretix peut appeler cette methode plusieurs fois pour le MEME paiement (le
        client revient en arriere, ou relance le paiement depuis sa commande). On
        reprend alors la session ouverte si elle vit encore : en ouvrir une seconde
        laisserait deux pages payables pour une seule commande.
        """
        order = payment.order
        if not self._currency_supported():
            raise PaymentException(_("Mobupay only accepts payments in EUR and XPF."))
        client = self.client(order.testmode)
        store = self.store()
        if client is None or (self.platform_mode and not store):
            raise PaymentException(
                _(
                    "This payment method is currently not available. Please choose "
                    "another one or contact the organizer."
                )
            )

        info = payment.info_data
        attempt = int(info.get("attempt") or 1)
        if info.get("paymentId"):
            resumed = self._resume_session(request, payment, client, info)
            if resumed is not _NEW_SESSION:
                return resumed
            attempt += 1

        payload, built, invoicing_reason = self._session_payload(payment)
        for note in built["notes"]:
            logger.info("Mobupay : charge utile de %s : %s", payment.full_id, note)
        if invoicing_reason:
            logger.info(
                "Mobupay : aucune facture demandée pour %s (%s).",
                payment.full_id,
                invoicing_reason,
            )
        key = logic.idempotency_key(
            sync.external_id(payment), self._fingerprint(order), attempt
        )
        try:
            session, invoicing_state, invoicing_error = self._open_session(
                client, payload, key, payment
            )
            checkout_url = session.get("checkoutUrl") or session.get("linkUrl")
            if not checkout_url:
                raise MobupayError("Mobupay n'a pas renvoyé d'URL de paiement.")
        except MobupayError as exc:
            logger.warning(
                "Mobupay : session refusée pour %s : %s", payment.full_id, exc
            )
            payment.fail(
                info=dict(info, attempt=attempt, error=str(exc)),
                log_data={
                    "error": str(exc),
                    "code": exc.code,
                    "http_status": exc.status,
                },
                send_mail=False,
            )
            raise PaymentException(
                _(
                    "We could not start the payment with Mobupay. Please try again. If "
                    "the problem persists, choose another payment method or contact the "
                    "organizer."
                )
            )

        if self.platform_mode and not platform.store_matches(
            store, session.get("store"), strict=True
        ):
            # La cle a encaisse ailleurs que sur la boutique demandee (cle liee a une
            # autre boutique, storeId ignore) : le client n'est PAS envoye sur cette page,
            # l'argent de cet organisateur se melangerait a celui d'un autre.
            logger.error(
                "Mobupay : session %s ouverte sur la boutique %s au lieu de %s (%s), "
                "client non redirigé.",
                session.get("paymentId"),
                session.get("store"),
                store,
                payment.full_id,
            )
            payment.fail(
                info=dict(
                    info,
                    attempt=attempt,
                    error="store_mismatch",
                    abandonedPaymentId=str(session.get("paymentId") or ""),
                ),
                log_data={"error": "store_mismatch", "expected": store},
                send_mail=False,
            )
            raise PaymentException(
                _(
                    "This payment method is currently not available. Please choose "
                    "another one or contact the organizer."
                )
            )

        recorded = sync.record_session(
            payment,
            previous_payment_id=info.get("paymentId") or "",
            paymentId=str(session.get("paymentId") or ""),
            sessionId=str(session.get("sessionId") or ""),
            checkoutUrl=checkout_url,
            expiresAt=session.get("expiresAt") or "",
            status=str(session.get("status") or "pending"),
            attempt=attempt,
            testmode=order.testmode,
            invoicing=invoicing_state or invoicing_reason or "",
            invoicingError=invoicing_error,
            degraded=built["degraded"],
            store=_store_label(session.get("store")) or store,
            storeId=_store_id(session.get("store")),
        )
        if not recorded:
            # La session precedente vient d'etre reglee (webhook arrive pendant
            # l'ouverture de celle-ci) : on n'envoie pas le client sur une seconde page
            # payable, et on garde la reference du paiement REELLEMENT regle.
            logger.warning(
                "Mobupay : %s confirmé pendant l'ouverture d'une nouvelle session, "
                "session %s abandonnée.",
                payment.full_id,
                session.get("paymentId"),
            )
            return None
        return self._redirect(request, checkout_url)

    def _resume_session(self, request, payment, client, info):
        """Reprend la session deja ouverte pour ce paiement, si elle vit encore."""
        try:
            remote = client.get_payment(info["paymentId"], timeout=READ_TIMEOUT)
        except MobupayError as exc:
            logger.info(
                "Mobupay : relecture impossible pour %s : %s", payment.full_id, exc
            )
            if info.get("checkoutUrl") and not logic.session_expired(
                info.get("expiresAt")
            ):
                # Mobupay injoignable : on reprend la session connue plutot que d'en
                # ouvrir une seconde, qui pourrait etre payee en plus de la premiere.
                if self._session_on_store(payment, info, None):
                    return self._redirect(request, info["checkoutUrl"])
            return _NEW_SESSION
        data = logic.payment_to_data(remote, sync.external_id(payment))
        transition = logic.transition(data.get("status"))
        if transition in ("done", "processing", "refund"):
            # L'argent a deja bouge : on l'enregistre, et pretix renvoie le client sur
            # sa commande. pretix n'attrape ici que `PaymentException` : un verrou
            # indisponible deviendrait une page d'erreur.
            try:
                sync.apply_data(payment, data)
            except LockTimeoutException:
                # Le client patiente au lieu de se voir proposer un second paiement ;
                # le webhook ou la reprise confirmeront.
                sync.mark_pending(payment)
                raise PaymentException(
                    _(
                        "We received your payment but could not mark your order as "
                        "paid yet, as the server is very busy. Please check back in a "
                        "couple of minutes."
                    )
                )
            return None
        if (
            transition in ("waiting", None)
            and info.get("checkoutUrl")
            and not logic.session_expired(info.get("expiresAt"))
            and self._session_on_store(payment, info, remote.get("store"))
        ):
            return self._redirect(request, info["checkoutUrl"])
        return _NEW_SESSION

    def _session_on_store(self, payment, info, remote_store):
        """En mode plateforme, la session connue est-elle sur la boutique attendue ?

        Sinon (boutique reattribuee depuis, session anterieure au mode plateforme), le
        client n'y est pas renvoye : une nouvelle session est ouverte. Un paiement deja
        regle sur l'ancienne session reste enregistre (relecture avant cet appel).
        """
        if not self.platform_mode:
            return True
        store = remote_store
        if not isinstance(store, dict) or not (store.get("id") or store.get("code")):
            store = {"id": info.get("storeId"), "code": info.get("store")}
        if platform.store_matches(self.store(), store, strict=True):
            return True
        logger.warning(
            "Mobupay : session %s de %s sur la boutique %s, attendue %s : "
            "nouvelle session.",
            info.get("paymentId"),
            payment.full_id,
            store.get("code") or store.get("id") or "?",
            self.store(),
        )
        return False

    def _session_payload(self, payment):
        """Corps de `POST /api/v1/payments/sessions` pour ce paiement."""
        order = payment.order
        currency = self.event.currency.upper()
        partial = to_minor_units(payment.amount, currency) != to_minor_units(
            order.total, currency
        )
        invoicing, reason = logic.invoicing_request(
            self.settings.get("invoicing"),
            self.settings.get("operation_type"),
            self.event.settings.get("invoice_generate"),
            order.invoices.filter(is_cancellation=False).exists(),
            partial_payment=partial,
        )
        built = order_builder.build(
            order,
            payment,
            with_items=self.settings.get("send_order_details", as_type=bool),
            with_customer=self.settings.get("send_customer_details", as_type=bool),
            invoicing=invoicing,
        )
        payload = {
            "order": built["order"],
            # Retour par NOTRE route, qui relit le paiement avant d'afficher la commande.
            # Ses parametres sont dans le chemin, jamais dans la requete : Mobupay ajoute
            # au retour `status`, `paymentId` et `reference` (SA reference de recu) en
            # REMPLACANT un parametre du meme nom (constate en recette Odoo).
            "redirectUrl": self.return_url(payment),
            "notificationUrl": self.webhook_url(),
            "externalId": sync.external_id(payment),
        }
        if order.email:
            payload["email"] = order.email
        language = logic.page_language(order.locale or self.event.settings.locale)
        if language:
            payload["languageCode"] = language
        # Boutique emettrice : champ de PREMIER NIVEAU, surtout PAS dans `order`, dont le
        # schema supprime les cles inconnues en silence.
        store_id = self.store()
        if store_id:
            payload["storeId"] = store_id
        return payload, built, reason

    def _open_session(self, client, payload, key, payment):
        """Cree la session, avec la ceinture de securite de facturation.

        UN PAIEMENT NE DOIT JAMAIS ECHOUER POUR UN MOTIF DE FACTURATION. Si l'API refuse
        la demande de facture, on retente une fois sans elle : l'organisateur encaisse,
        et le motif reste dans le journal de la commande. La nouvelle tentative a sa
        propre cle d'idempotence : la premiere n'a rien cree.

        :return: (session, etat de la facturation, motif du refus)
        """
        try:
            session = client.create_session(payload, key)
        except MobupayError as exc:
            if not (exc.is_invoicing_error and "invoicing" in payload["order"]):
                raise
            fallback = dict(payload)
            fallback["order"] = dict(payload["order"])
            fallback["order"].pop("invoicing", None)
            logger.warning(
                "Mobupay : facturation refusée par l'API pour %s, nouvelle tentative "
                "sans elle : %s",
                payment.full_id,
                exc,
            )
            session = client.create_session(fallback, key + "-sans-facture")
            payment.order.log_action(
                "pretix_mobupay.invoice_not_requested",
                data={"local_id": payment.local_id, "error": str(exc)},
            )
            return session, "refused", str(exc)
        state = "requested" if "invoicing" in payload["order"] else None
        return session, state, ""

    def _redirect(self, request, url):
        """Dans le widget pretix, la page de paiement s'ouvre hors du cadre : une page
        de carte (3-D Secure) refuse en general d'etre affichee dans une iframe."""
        if request is not None and request.session.get("iframe_session", False):
            return safelink(url, framebreak=True)
        return url

    @staticmethod
    def _fingerprint(order):
        return order.tagged_secret(IDEMPOTENCY_TAG, 12)

    def payment_pending_render(self, request, payment):
        template = get_template("pretix_mobupay/pending.html")
        return template.render({"request": request, "payment": payment})

    # ── Back-office ─────────────────────────────────────────────────────────

    def payment_control_render(self, request, payment):
        template = get_template("pretix_mobupay/control.html")
        return template.render(
            {"request": request, "payment": payment, "info": payment.info_data}
        )

    def payment_control_render_short(self, payment):
        return payment.info_data.get("paymentId") or ""

    def refund_control_render(self, request, refund):
        template = get_template("pretix_mobupay/refund_control.html")
        return template.render(
            {"request": request, "refund": refund, "info": refund.info_data}
        )

    def refund_control_render_short(self, refund):
        return refund.info_data.get("refundId") or ""

    def api_payment_details(self, payment):
        info = payment.info_data
        return {
            "payment_id": info.get("paymentId"),
            "status": info.get("status"),
            "testmode": info.get("testmode"),
        }

    def api_refund_details(self, refund):
        info = refund.info_data
        return {"refund_id": info.get("refundId"), "status": info.get("status")}

    def matching_id(self, payment):
        return payment.info_data.get("paymentId") or None

    def refund_matching_id(self, refund):
        return refund.info_data.get("refundId") or None

    def shred_payment_info(self, obj):
        """Ne garde que les references Mobupay, qui ne sont pas des donnees personnelles
        et servent encore au rapprochement comptable."""
        info = obj.info_data
        kept = {
            key: info[key]
            for key in ("paymentId", "refundId", "status", "testmode", "attempt")
            if key in info
        }
        kept["_shredded"] = True
        obj.info_data = kept
        obj.save(update_fields=["info"])

    # ── Remboursement ───────────────────────────────────────────────────────

    def payment_refund_supported(self, payment):
        return bool(payment.info_data.get("paymentId")) and bool(
            self.api_key(payment.order.testmode)
        )

    def payment_partial_refund_supported(self, payment):
        # L'API accepte plusieurs remboursements partiels, jusqu'au montant paye.
        return self.payment_refund_supported(payment)

    def execute_refund(self, refund):
        """Rembourse depuis pretix, en une ou plusieurs fois, jusqu'au montant paye.

        La ligne du paiement est verrouillee pendant l'appel : le webhook du meme
        remboursement attend qu'il soit enregistre, et ne le compte pas une seconde fois
        (voir `sync._reflect_refund`).
        """
        payment = refund.payment
        payment_id = payment.info_data.get("paymentId")
        if not payment_id:
            raise PaymentException(
                _(
                    "This payment has no Mobupay reference and cannot be refunded automatically."
                )
            )
        client = self.client(payment.order.testmode, timeout=SESSION_TIMEOUT)
        if client is None:
            raise PaymentException(
                _("No Mobupay API key is configured for this environment.")
            )
        currency = self.event.currency.upper()
        reason = "pretix %s" % refund.full_id
        if getattr(refund, "comment", None):
            reason = "%s : %s" % (reason, refund.comment)
        key = "pretix-refund-%s-%s" % (
            sync.external_id(refund),
            self._fingerprint(payment.order),
        )
        try:
            with transaction.atomic():
                OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
                try:
                    body = client.refund(
                        payment_id,
                        amount_minor=to_minor_units(refund.amount, currency),
                        reason=reason,
                        idempotency_key=key,
                    )
                except MobupayError as exc:
                    if not (exc.is_network_error or exc.status >= 500):
                        raise
                    # ISSUE INCERTAINE : Mobupay a pu rembourser sans que la reponse
                    # arrive. Marquer le remboursement en echec inviterait a le refaire,
                    # avec une nouvelle cle d'idempotence : le client serait rembourse
                    # deux fois. Il reste a faire ; le webhook du remboursement, s'il a
                    # eu lieu, le conclura (`sync._reflect_refund`).
                    logger.warning(
                        "Mobupay : issue incertaine du remboursement %s : %s",
                        refund.full_id,
                        exc,
                    )
                    refund.info_data = {"error": str(exc), "uncertain": True}
                    refund.save(update_fields=["info"])
                    return
                status = str(body.get("status") or "").lower()
                refund.info_data = {
                    "refundId": str(body.get("id") or body.get("refundId") or ""),
                    "status": status,
                    "originalAmount": body.get("originalAmount"),
                    "originalCurrency": body.get("originalCurrency"),
                }
                refund.save(update_fields=["info"])
                outcome = logic.refund_outcome(status)
                if outcome == "refused":
                    raise MobupayError("Remboursement refusé (%s)." % status)
                if outcome == "pending":
                    # Accepte mais pas (encore) execute, ou statut inconnu : le webhook
                    # de Mobupay le marquera fait.
                    refund.state = OrderRefund.REFUND_STATE_TRANSIT
                    refund.save(update_fields=["state"])
                else:
                    refund.done()
        except MobupayError as exc:
            logger.warning(
                "Mobupay : remboursement refusé pour %s : %s", refund.full_id, exc
            )
            refund.info_data = dict(refund.info_data, error=str(exc))
            refund.save(update_fields=["info"])
            raise PaymentException(
                _("Mobupay refused the refund: %(error)s") % {"error": exc}
            )


def _key_validator(env):
    """Une cle de l'autre environnement est refusee des la saisie."""

    def validate(value):
        value = (value or "").strip()
        if not value or value == SECRET_REDACTED:
            return
        actual = logic.key_environment(value)
        if actual == env:
            return
        if actual == "test":
            raise ValidationError(
                _(
                    "This is a test key (sk_test_…). Enter it in the “Test API key” "
                    "field: here, payments would not actually be collected."
                )
            )
        if actual == "live":
            raise ValidationError(
                _(
                    "This is a live key (sk_live_…). Enter it in the “Live API key” "
                    "field: here, test orders would be charged for real."
                )
            )
        raise ValidationError(
            _(
                "Mobupay API keys start with sk_live_ or sk_test_. Check that you "
                "copied the whole key."
            )
        )

    return validate


def describe_check(testmode, result):
    """(niveau, message) pour le resultat d'une verification de cle."""
    env = gettext("Test environment") if testmode else gettext("Live environment")
    status = (result or {}).get("status")
    if status == "ok":
        detail = (
            gettext("connection verified. No real payment will be collected.")
            if testmode
            else gettext("connection verified. Payments will be real.")
        )
        level = "success"
    elif status == "missing":
        detail = (
            gettext(
                "no API key. Mobupay is not offered while your shop is in test mode."
            )
            if testmode
            else gettext("no API key. Mobupay is not offered for real orders.")
        )
        level = "info"
    elif status == "wrong_environment":
        detail = gettext(
            "the saved key belongs to the other environment and is not used."
        )
        level = "error"
    elif status == "refused":
        detail = gettext("Mobupay refused the API key.")
        level = "error"
    elif status == "unreachable":
        detail = gettext(
            "Mobupay could not be reached (%(error)s). Your settings are saved: check "
            "the connection again later."
        ) % {"error": (result or {}).get("message") or "?"}
        level = "warning"
    elif status == "no_secret":
        detail = gettext(
            "the key is valid, but Mobupay returned no webhook signing secret. Orders "
            "will be confirmed when customers come back and by the periodic check, but "
            "notifications cannot be verified."
        )
        level = "warning"
    else:
        detail = gettext("not checked yet. Save your settings or check the connection.")
        level = "info"
    return (
        level,
        gettext("%(environment)s: %(detail)s") % {"environment": env, "detail": detail},
    )


def url_warning(url):
    """Avertissement si Mobupay ne pourra pas livrer ses notifications, sinon None.

    Sans notification, une commande se confirme quand meme : au retour du client, ou par
    la reprise periodique. Ce qui ne remonte PAS, c'est ce qui se passe hors de pretix :
    un remboursement fait depuis l'espace marchand Mobupay.
    """
    problem = logic.base_url_problem(url)
    if problem == "local":
        return gettext(
            "Mobupay cannot deliver its notifications to %(url)s. Orders will still be "
            "confirmed when customers come back to your shop and by the periodic check, "
            "but a refund made from your Mobupay merchant area will not appear in "
            "pretix. This is expected on a development machine."
        ) % {"url": url}
    if problem == "not_https":
        return gettext(
            "%(url)s is not served over HTTPS: Mobupay will not deliver its "
            "notifications there. Orders will still be confirmed when customers come "
            "back and by the periodic check, but a refund made from your Mobupay "
            "merchant area will not appear in pretix."
        ) % {"url": url}
    return None
