"""Webhook, page de retour et verification de la connexion.

Le webhook est la SEULE source de verite sur l'issue d'un paiement : le retour
navigateur ne prouve rien, un client pouvant fermer son onglet avant la redirection ou
la falsifier. La page de retour ne fait que RELIRE l'etat reel aupres de Mobupay, avec la
cle de l'organisateur : elle ne peut rien forger.
"""

import json
import logging
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic import FormView
from pretix.base.models import Order
from pretix.base.services.locking import LockTimeoutException
from pretix.control.permissions import (
    AdministratorPermissionRequiredMixin,
    EventPermissionRequiredMixin,
)
from pretix.helpers.http import redirect_to_url
from pretix.multidomain.urlreverse import eventreverse

from . import logic, platform, sync
from .client import MobupayError
from .payment import RETURN_TAG

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def webhook(request, *args, **kwargs):
    """Webhook Mobupay. Son URL part avec chaque paiement : une par evenement pretix.

    Trois exigences, chacune tiree d'un piege reel (module Odoo) :

      1. Le corps est lu BRUT (`request.body`), jamais re-serialise.
      2. La signature est verifiee AVANT tout effet, avec le secret de l'environnement
         de la commande visee (test ou production).
      3. 200 quand l'evenement ne nous concerne pas, sinon Mobupay rejoue
         indefiniment ; 403 pour une signature fausse, que Mobupay ne rejoue pas ; 503
         quand l'evenement ne peut pas etre traite MAINTENANT (pretix occupe, secret a
         redemander, capture pas encore vue), et 500 quand NOTRE code echoue, pour que
         Mobupay rejoue au lieu de perdre la confirmation.
    """
    provider = request.event.get_payment_providers().get(sync.IDENTIFIER)
    if provider is None:
        return HttpResponse("ignored", status=200)

    raw = request.body
    # La donnee est lue SANS confiance, seulement pour trouver le paiement, donc le
    # secret a utiliser : rien n'est applique avant que la signature soit verifiee.
    try:
        unverified = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError, RecursionError):
        unverified = {}
    data = unverified.get("data") if isinstance(unverified, dict) else None
    payment = sync.find_payment(request.event, data if isinstance(data, dict) else {})

    # Un evenement qui ne designe aucun paiement de cet evenement (autre instance,
    # rejeu tardif) est verifie avec les deux secrets, sans jamais redemander le secret
    # a Mobupay : on ne lit pas un contenu non authentifie, meme pour l'ignorer.
    modes = [payment.order.testmode] if payment is not None else [False, True]
    event, error = None, None
    for testmode in modes:
        try:
            event = sync.verify_event(
                provider, raw, request.headers, testmode, refetch=payment is not None
            )
            break
        except MobupayError as exc:
            error = exc
    if event is None:
        if isinstance(error, sync.RetryLater):
            logger.warning("Mobupay : webhook à rejouer plus tard : %s", error)
            return HttpResponse("retry later", status=503)
        logger.warning("Mobupay : webhook rejeté : %s", error)
        return HttpResponse("invalid signature", status=403)

    if payment is None:
        logger.info(
            "Mobupay : évènement %s sans paiement dans cet événement, ignoré.",
            event.get("type"),
        )
        return HttpResponse("ignored", status=200)

    try:
        sync.handle_event(payment, event)
    except (LockTimeoutException, sync.RetryLater):
        return HttpResponse("busy, retry later", status=503)
    except Exception:  # noqa: BLE001 -- NOTRE code a echoue : Mobupay doit rejouer
        logger.exception(
            "Mobupay : erreur en appliquant l'évènement %s", event.get("type")
        )
        return HttpResponse("error", status=500)
    return HttpResponse("ok", status=200)


@method_decorator(xframe_options_exempt, "dispatch")
class ReturnView(View):
    """Retour du client depuis la page de paiement.

    Relit le paiement aupres de Mobupay AVANT d'afficher la commande : le client voit sa
    confirmation a l'arrivee, que le webhook soit deja passe ou non.
    """

    def get(self, request, *args, **kwargs):
        try:
            order = request.event.orders.get_with_secret_check(
                code=kwargs["order"],
                received_secret=kwargs["hash"].lower(),
                tag=RETURN_TAG,
            )
        except Order.DoesNotExist:
            raise Http404("Unknown order")
        payment = get_object_or_404(
            order.payments, pk=kwargs["payment"], provider=sync.IDENTIFIER
        )

        result = None
        # Un paiement que pretix a clos (le client en a relance un autre) est relu lui
        # aussi : sa page Mobupay, restee ouverte dans un onglet, a pu etre reglee.
        if sync.pollable(payment):
            try:
                result = sync.poll(payment, min_interval=2)
            except LockTimeoutException:
                sync.mark_pending(payment)
                messages.error(
                    request,
                    _(
                        "We received your payment but could not mark your order as "
                        "paid yet, as the server is very busy. Please check back in a "
                        "couple of minutes."
                    ),
                )
            payment.refresh_from_db()

        if payment.state not in sync.PAID_STATES:
            # `status` est ajoute par Mobupay au retour. Il n'est PAS une preuve (il est
            # falsifiable) : il ne confirme rien.
            hint = logic.return_hint(request.GET.get("status"))
            if hint == "done":
                # Mobupay annonce un paiement abouti que la relecture ne voit pas encore :
                # le client patiente au lieu de se voir proposer un second paiement. Le
                # webhook ou la reprise periodique trancheront.
                if not sync.mark_pending(payment) and payment.state in (
                    sync.CLOSED_STATES
                ):
                    messages.info(
                        request,
                        _(
                            "Mobupay has not confirmed your payment yet. Your order "
                            "will be updated as soon as it is: please reload this page "
                            "in a moment."
                        ),
                    )
            elif payment.state in sync.CLOSED_STATES or hint in ("cancel", "error"):
                messages.warning(
                    request,
                    _(
                        "Your payment was not completed. You can try again from your "
                        "order page."
                    ),
                )

        if result == "confirmed_quota_exceeded":
            # pretix refuse de valider la commande : produit epuise, delai de paiement
            # depasse, bon deja utilise... Le message reste general.
            messages.error(
                request,
                _(
                    "We received your payment, but your order could not be confirmed "
                    "automatically (for example because a product is sold out or the "
                    "payment deadline has passed). Please contact the organizer."
                ),
            )

        order.refresh_from_db()
        url = eventreverse(
            request.event,
            "presale:event.order",
            kwargs={"order": order.code, "secret": order.secret},
        )
        if order.status == Order.STATUS_PAID:
            url += "?paid=yes"
        return redirect_to_url(url)


class VerifyConnectionView(EventPermissionRequiredMixin, View):
    """« Vérifier la connexion » : rejoue les controles des reglages, a la demande."""

    permission = "event.settings.payment:write"

    def post(self, request, *args, **kwargs):
        target = reverse(
            "control:event.settings.payment.provider",
            kwargs={
                "organizer": request.organizer.slug,
                "event": request.event.slug,
                "provider": sync.IDENTIFIER,
            },
        )
        provider = request.event.get_payment_providers().get(sync.IDENTIFIER)
        if provider is None:
            messages.error(
                request, _("The Mobupay plugin is not active for this event.")
            )
            return redirect(target)
        for level, text in provider.verify_connection():
            getattr(messages, level)(request, text)
        return redirect(target)


class StoreForm(forms.Form):
    """Boutique de l'organisateur et surcharges par evenement."""

    def __init__(self, *args, organizer, events, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = list(events)
        self.fields["store"] = forms.CharField(
            label=_("Mobupay store"),
            required=False,
            initial=platform.organizer_store(organizer),
            validators=[_store_validator],
        )
        for event in self.events:
            self.fields["event_%d" % event.pk] = forms.CharField(
                label=str(event.name),
                help_text=event.slug,
                required=False,
                initial=platform.event_override(event),
                validators=[_store_validator],
            )

    @property
    def event_fields(self):
        return [self["event_%d" % event.pk] for event in self.events]


def _store_validator(value):
    try:
        platform.normalize(value)
    except ValueError:
        raise ValidationError(
            _(
                "Enter the code (for example PAITA) or the identifier (sto_…) of the "
                "store, as shown in the Mobupay merchant area."
            )
        )


class StoreView(AdministratorPermissionRequiredMixin, FormView):
    """Attribution des boutiques Mobupay : equipe de l'instance seulement (session
    administrateur), jamais l'organisateur, qui pourrait sinon encaisser sur la
    boutique d'un autre."""

    template_name = "pretix_mobupay/stores.html"
    form_class = StoreForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["organizer"] = self.request.organizer
        kwargs["events"] = self.request.organizer.events.order_by("-date_from", "slug")
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["platform_mode"] = platform.enabled()
        ctx["events"] = ctx["form"].events
        return ctx

    def form_valid(self, form):
        user = self.request.user
        with transaction.atomic():
            platform.set_organizer_store(
                self.request.organizer, form.cleaned_data["store"], user=user
            )
            for event in form.events:
                platform.set_event_store(
                    event, form.cleaned_data["event_%d" % event.pk], user=user
                )
        messages.success(self.request, _("Your changes have been saved."))
        return redirect(self.request.path)
