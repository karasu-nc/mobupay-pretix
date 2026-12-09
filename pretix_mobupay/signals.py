from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from pretix.base.logentrytypes import (
    LogEntryType,
    OrderLogEntryType,
    log_entry_types,
)
from pretix.base.settings import settings_hierarkey
from pretix.base.signals import (
    event_live_issues,
    periodic_task,
    register_payment_providers,
)
from pretix.helpers.periodic import minimum_interval

from . import logic


@receiver(register_payment_providers, dispatch_uid="payment_mobupay")
def register_payment_provider(sender, **kwargs):
    from .payment import Mobupay

    return Mobupay


@receiver(periodic_task, dispatch_uid="payment_mobupay_poll_pending")
@minimum_interval(minutes_after_success=5, minutes_after_error=5)
def poll_pending_payments(sender, **kwargs):
    """Reprise : rattrape les paiements encaisses dont le webhook ne s'est pas vu."""
    from .tasks import poll_pending_payments as task

    task.apply_async()


@receiver(event_live_issues, dispatch_uid="payment_mobupay_live_issues")
def live_issues(sender, **kwargs):
    """Un moyen de paiement active ne doit jamais disparaitre en silence de la boutique."""
    provider = sender.get_payment_providers().get("mobupay")
    if provider is None or not provider.is_enabled:
        return None
    if sender.currency.upper() not in logic.SUPPORTED_CURRENCIES:
        return _(
            "Mobupay is enabled, but it only collects payments in EUR and XPF: it will "
            "not be offered to your customers."
        )
    if provider.platform_mode and not provider.store():
        return _(
            "Mobupay is enabled, but no Mobupay store has been assigned to this "
            "organizer yet: it will not be offered to your customers. Contact the team "
            "running this pretix instance."
        )
    if not provider.api_key(testmode=False):
        return _(
            "Mobupay is enabled, but no live API key is configured: it will not be "
            "offered to your customers."
        )
    return None


STATUS_LABELS = {
    "captured": _("payment captured"),
    "authorized": _("payment authorized"),
    "transit": _("payment captured"),
    "succeeded": _("payment captured"),
    "pending": _("waiting for the customer"),
    "processing": _("payment being processed"),
    "failed": _("payment declined"),
    "refused": _("payment declined"),
    "declined": _("payment declined"),
    "cancelled": _("payment canceled"),
    "canceled": _("payment canceled"),
    "expired": _("payment page expired"),
    "refunded": _("payment refunded"),
    "partially_refunded": _("payment partially refunded"),
}


@log_entry_types.new_from_dict(
    {
        "pretix_mobupay.invoice_not_requested": _(
            "Mobupay refused the invoice request ({error}). The payment page was "
            "opened without it: Mobupay will not issue an invoice for this payment."
        ),
        "pretix_mobupay.amount_mismatch": _(
            "Mobupay reported a payment with a different amount. It was not confirmed "
            "automatically: please check it in your Mobupay merchant area."
        ),
        "pretix_mobupay.refunded_before_confirmation": _(
            "Mobupay reports that this payment was captured and then fully refunded "
            "before pretix could confirm it. The payment has been closed: please check "
            "it in your Mobupay merchant area."
        ),
        "pretix_mobupay.second_payment": _(
            "Mobupay reported a second payment for this order. It has been recorded as "
            "a separate payment, so that you can refund it."
        ),
    }
)
class MobupayOrderLogEntryType(OrderLogEntryType):
    pass


class MobupayEventLogEntryType(OrderLogEntryType):
    action_type = "pretix_mobupay.event"

    def display(self, logentry, data):
        status = str(data.get("status") or "")
        label = STATUS_LABELS.get(status, status or "?")
        return _("Mobupay notification: {status}.").format(status=label)


log_entry_types.register(MobupayEventLogEntryType())


class MobupayStoreLogEntryType(LogEntryType):
    """Boutique attribuee ou retiree par l'equipe de l'instance (organisateur ou
    evenement)."""

    action_type = "pretix_mobupay.store_changed"

    def display(self, logentry, data):
        if data.get("store"):
            return _("Mobupay store set to {store}.").format(store=data["store"])
        return _("Mobupay store removed.")


log_entry_types.register(MobupayStoreLogEntryType())

# Le moyen de paiement s'installe DESACTIVE (`_enabled` vaut faux par defaut) : il ne
# doit jamais arriver pret a encaisser. Le detail de commande et les coordonnees du
# client sont transmis par defaut, comme dans les autres connecteurs.
settings_hierarkey.add_default("payment_mobupay_send_order_details", True, bool)
settings_hierarkey.add_default("payment_mobupay_send_customer_details", True, bool)
settings_hierarkey.add_default("payment_mobupay_invoicing", "no", str)
settings_hierarkey.add_default(
    "payment_mobupay_operation_type", logic.DEFAULT_OPERATION_TYPE, str
)
