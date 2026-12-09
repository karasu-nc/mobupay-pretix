"""Attribue la boutique Mobupay d'un organisateur (ou d'un evenement) en mode plateforme.

    python -m pretix mobupay_store <organisateur>                 # affiche
    python -m pretix mobupay_store <organisateur> PAITA           # attribue
    python -m pretix mobupay_store <organisateur> PAITA --event e # surcharge un evenement
    python -m pretix mobupay_store <organisateur> --clear [--event e]

Equivalent de la page « Boutiques Mobupay » (session administrateur), pour les scripts
de deploiement.
"""

from django.core.management.base import BaseCommand, CommandError
from django_scopes import scopes_disabled
from pretix.base.models import Organizer

from ... import platform


class Command(BaseCommand):
    help = "Assign the Mobupay store of an organizer, or of one of its events."

    def add_arguments(self, parser):
        parser.add_argument("organizer", help="Organizer slug")
        parser.add_argument("store", nargs="?", default=None, help="Store code or id")
        parser.add_argument("--event", help="Event slug (override for this event)")
        parser.add_argument(
            "--clear", action="store_true", help="Remove the store instead"
        )

    @scopes_disabled()
    def handle(self, *args, **options):
        try:
            organizer = Organizer.objects.get(slug=options["organizer"])
        except Organizer.DoesNotExist:
            raise CommandError("Organisateur inconnu : %s" % options["organizer"])
        event = None
        if options["event"]:
            event = organizer.events.filter(slug=options["event"]).first()
            if event is None:
                raise CommandError("Événement inconnu : %s" % options["event"])
        if options["clear"] and options["store"]:
            raise CommandError("--clear ne prend pas de boutique.")

        if options["store"] is None and not options["clear"]:
            self._show(organizer, event)
            return
        code = "" if options["clear"] else options["store"]
        try:
            if event is not None:
                changed = platform.set_event_store(event, code)
            else:
                changed = platform.set_organizer_store(organizer, code)
        except ValueError:
            raise CommandError("Code de boutique invalide : %s" % code)
        if not platform.enabled():
            self.stderr.write(
                "Attention : aucune clé d'instance ([mobupay] api_key_live / "
                "api_key_test), la boutique n'est pas utilisée."
            )
        self._show(organizer, event)
        if not changed:
            self.stdout.write("(inchangé)")

    def _show(self, organizer, event):
        if event is not None:
            self.stdout.write(
                "%s/%s : %s"
                % (organizer.slug, event.slug, platform.event_store(event) or "-")
            )
        else:
            self.stdout.write(
                "%s : %s" % (organizer.slug, platform.organizer_store(organizer) or "-")
            )
