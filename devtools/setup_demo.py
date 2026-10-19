"""Organisateur, evenement et billets de demonstration, branches sur Mobupay.

Execute par `devtools/demo.sh setup`, dans le shell de pretix. Rejouable : ce qui
existe deja n'est pas recree, les reglages Mobupay sont reposes.

Variables d'environnement :
    MOBUPAY_API_BASE   base de l'API (defaut : le simulateur, http://localhost:8765)
    MOBUPAY_LIVE_KEY   cle sk_live_ (defaut : une cle factice pour le simulateur ; vide :
                       l'evenement passe en mode test)
    MOBUPAY_TEST_KEY   cle sk_test_ (defaut : une cle factice pour le simulateur)
"""

import os
import secrets
from datetime import timedelta
from decimal import Decimal
from django.utils.timezone import now
from django_scopes import scopes_disabled
from i18nfield.strings import LazyI18nString
from pathlib import Path
from pretix.base.models import Event, Item, Organizer, Quota, Team, User

API_BASE = os.environ.get("MOBUPAY_API_BASE", "http://localhost:8765")
LIVE_KEY = os.environ.get("MOBUPAY_LIVE_KEY", "sk_live_simulateur")
TEST_KEY = os.environ.get("MOBUPAY_TEST_KEY", "sk_test_simulateur")
RUN = Path(os.environ["PRETIX_CONFIG_FILE"]).parent
SITE = os.environ.get("PRETIX_SITE", "http://localhost:8347")

with scopes_disabled():
    organizer, _created = Organizer.objects.get_or_create(
        slug="mobulia", defaults={"name": "Mobulia"}
    )
    event = Event.objects.filter(organizer=organizer, slug="concert").first()
    if event is None:
        event = Event.objects.create(
            organizer=organizer,
            slug="concert",
            name=LazyI18nString(
                {"fr": "Concert au Mont-Dore", "en": "Concert at Mont-Dore"}
            ),
            currency="XPF",
            date_from=now() + timedelta(days=30),
            live=True,
            plugins="pretix.plugins.banktransfer,pretix_mobupay",
        )
        event.settings.set("timezone", "Pacific/Noumea")
        event.settings.set("locales", ["fr", "en"])
        event.settings.set("locale", "fr")
        event.settings.set("invoice_address_asked", True)
        tgc = event.tax_rules.create(
            name=LazyI18nString({"fr": "TGC", "en": "TGC"}),
            rate=Decimal("11.00"),
            price_includes_tax=True,
        )
        adult = Item.objects.create(
            event=event,
            name=LazyI18nString({"fr": "Billet adulte", "en": "Adult ticket"}),
            default_price=Decimal("5000"),
            tax_rule=tgc,
            admission=True,
        )
        child = Item.objects.create(
            event=event,
            name=LazyI18nString({"fr": "Billet enfant", "en": "Child ticket"}),
            default_price=Decimal("2500"),
            tax_rule=tgc,
            admission=True,
        )
        quota = Quota.objects.create(event=event, name="Salle", size=200)
        quota.items.add(adult, child)
        event.settings.set("service_fee_abs", Decimal("200"))
        event.settings.set("tax_rule_payment", "default")

    # Sans cle de production (recette contre l'environnement de test de Mobupay),
    # l'evenement passe en mode test : ses commandes partent avec la cle sk_test_.
    if not LIVE_KEY and event.testmode is False:
        event.testmode = True
        event.save(update_fields=["testmode"])
    event.settings.set("payment_mobupay__enabled", True)
    event.settings.set("payment_mobupay_api_key_live", LIVE_KEY)
    event.settings.set("payment_mobupay_api_key_test", TEST_KEY)
    event.settings.set("payment_mobupay_api_base", API_BASE)
    provider = event.get_payment_providers()["mobupay"]
    for testmode in (False, True):
        result = provider.check_key(testmode)
        print(
            "Mobupay, %s : %s"
            % ("test" if testmode else "production", result["status"])
        )

    email = "demo@mobupay.localhost"
    credentials = RUN / "admin.txt"
    user = User.objects.filter(email=email).first()
    if user is None:
        password = secrets.token_urlsafe(12)
        user = User.objects.create_user(email, password)
        credentials.write_text("%s\n%s\n" % (email, password))
        credentials.chmod(0o600)
    team, _created = Team.objects.get_or_create(
        organizer=organizer,
        name="Administrateurs",
        defaults={
            "all_events": True,
            "all_event_permissions": True,
            "all_organizer_permissions": True,
        },
    )
    team.members.add(user)

print("Boutique        : %s/mobulia/concert/" % SITE)
print("Administration  : %s/control/  (identifiants dans %s)" % (SITE, credentials))
