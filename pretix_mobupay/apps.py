from django.utils.translation import gettext_lazy

from . import __version__

try:
    from pretix.base.plugins import PluginConfig
except ImportError:
    raise RuntimeError("Please use pretix 2026.6 or above to run this plugin!")


class PluginApp(PluginConfig):
    default = True
    name = "pretix_mobupay"
    verbose_name = "Mobupay"

    class PretixPluginMeta:
        name = gettext_lazy("Mobupay")
        author = "Mobulia Payment Solutions"
        description = gettext_lazy(
            "Accept card payments in XPF and EUR with Mobupay, in New Caledonia and the "
            "Pacific. Your customers pay on a secure page hosted by Mobupay: card details "
            "never pass through your server."
        )
        visible = True
        version = __version__
        category = "PAYMENT"
        picture = "pretix_mobupay/logo.png"
        # Les trois series encore maintenues par pretix au moment de la 1.0.0. Les
        # permissions fines (2026.4) et `safelink(framebreak=...)` (2026.6) n'existent
        # pas avant : le plugin ne demarrerait pas.
        compatibility = "pretix>=2026.6.0"
        settings_links = [
            (
                (gettext_lazy("Payment"), gettext_lazy("Mobupay")),
                "control:event.settings.payment.provider",
                {"provider": "mobupay"},
            ),
        ]
        navigation_links = []

    def ready(self):
        from . import signals  # NOQA
