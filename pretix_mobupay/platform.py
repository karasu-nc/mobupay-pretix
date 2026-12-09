"""Mode plateforme : un compte Mobupay pour toute l'instance, une boutique par organisateur.

Une instance pretix mutualisee (plusieurs organisateurs, une equipe qui l'exploite)
encaisse sur UN compte Mobupay, decoupe en boutiques : chaque organisateur encaisse sur
la sienne. La cle d'API est alors celle de l'INSTANCE (pretix.cfg, section `[mobupay]`,
ou variables `PRETIX_MOBUPAY_API_KEY_LIVE` / `_TEST`) : les organisateurs ne la voient
jamais et ne peuvent pas la remplacer.

La boutique est attribuee par l'equipe de l'instance (session administrateur de pretix),
jamais par l'organisateur : sinon chacun pourrait encaisser sur la boutique d'un autre.
Elle est rangee hors des reglages que pretix laisse modifier (formulaires, API) :

- par organisateur, la boutique de tous ses evenements ;
- par evenement, une surcharge, liee a l'organisateur qui l'a recue : copie dans un
  evenement d'un autre organisateur, elle ne vaut rien.

SANS BOUTIQUE ATTRIBUEE, MOBUPAY N'EST PAS PROPOSE. Jamais de repli sur la boutique par
defaut du compte : les paiements d'un organisateur y seraient melanges a ceux des autres.
"""

import re
from django.conf import settings as django_settings

ORGANIZER_STORE = "payment_mobupay_platform_store"
EVENT_STORE = "payment_mobupay_platform_store_event"
#: Identifiant (`sto_…`) ou code de boutique (`PAITA`).
STORE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def instance_key(testmode):
    """Cle de l'instance pour cet environnement, ou ""."""
    name = "api_key_test" if testmode else "api_key_live"
    value = django_settings.CONFIG_FILE.get("mobupay", name, fallback="")
    return (value or "").strip()


def enabled():
    """Mode plateforme : une cle d'instance est configuree."""
    return bool(instance_key(False) or instance_key(True))


def normalize(code):
    """Code de boutique nettoye, ou "" ; ValueError s'il n'a pas la forme attendue."""
    code = (code or "").strip()
    if code and not STORE_PATTERN.match(code):
        raise ValueError(code)
    return code


def organizer_store(organizer):
    # Lu sur l'organisateur lui-meme : un reglage d'evenement du meme nom ne compte pas.
    return (organizer.settings.get(ORGANIZER_STORE) or "").strip()


def event_override(event):
    """Surcharge de l'evenement, si elle a ete donnee a SON organisateur."""
    value = event.settings.get(EVENT_STORE, as_type=dict) or {}
    if not isinstance(value, dict) or value.get("organizer") != event.organizer_id:
        return ""
    return (value.get("store") or "").strip()


def event_store(event):
    """Boutique sur laquelle cet evenement encaisse, ou "" si aucune n'est attribuee."""
    return event_override(event) or organizer_store(event.organizer)


def set_organizer_store(organizer, code, user=None):
    """Attribue (ou retire, avec "") la boutique de l'organisateur. Journalise."""
    code = normalize(code)
    previous = organizer_store(organizer)
    if code == previous:
        return False
    if code:
        organizer.settings.set(ORGANIZER_STORE, code)
    else:
        organizer.settings.delete(ORGANIZER_STORE)
    organizer.log_action(
        "pretix_mobupay.store_changed",
        user=user,
        data={"store": code, "previous": previous},
    )
    return True


def set_event_store(event, code, user=None):
    """Surcharge (ou retire, avec "") la boutique d'un evenement. Journalise."""
    code = normalize(code)
    previous = event_override(event)
    if code == previous and (code or not event.settings.get(EVENT_STORE)):
        return False
    if code:
        event.settings.set(
            EVENT_STORE, {"organizer": event.organizer_id, "store": code}
        )
    else:
        event.settings.delete(EVENT_STORE)
    event.log_action(
        "pretix_mobupay.store_changed",
        user=user,
        data={"store": code, "previous": previous},
    )
    return True


def store_matches(expected, store, strict=False):
    """La boutique renvoyee par Mobupay (`{id, code, name}`) est-elle celle demandee ?

    Sans objet `store` exploitable dans la reponse, on ne peut rien conclure : True, sauf
    en mode `strict` (plateforme), ou l'on exige la preuve de la boutique.
    """
    if not expected:
        return not strict
    if not isinstance(store, dict):
        return not strict
    known = {str(store.get(k) or "").strip().upper() for k in ("id", "code")} - {""}
    if not known:
        return not strict
    return expected.strip().upper() in known
