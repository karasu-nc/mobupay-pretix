"""La traduction francaise doit rester complete : le marche de Mobupay est francophone."""

import re
from django.utils import translation
from pathlib import Path

PO = Path(__file__).parent.parent / "pretix_mobupay/locale/fr/LC_MESSAGES/django.po"


def entries():
    """(msgid, msgstr) de chaque entree du catalogue, en-tete exclu."""
    text = PO.read_text(encoding="utf-8")
    for block in re.split(r"\n\s*\n", text):
        if block.lstrip().startswith("#~"):
            continue  # entree obsolete
        found_id = re.search(r'msgid ((?:".*"\n?)+)', block)
        found_str = re.search(r'msgstr ((?:".*"\n?)+)', block)
        if not found_id or not found_str:
            continue
        msgid = "".join(re.findall(r'"(.*)"', found_id.group(1)))
        msgstr = "".join(re.findall(r'"(.*)"', found_str.group(1)))
        if msgid:
            yield msgid, msgstr


def test_catalog_is_complete():
    pairs = list(entries())
    assert len(pairs) > 100
    untranslated = [msgid for msgid, msgstr in pairs if not msgstr]
    assert untranslated == []
    assert "#, fuzzy" not in PO.read_text(encoding="utf-8").split("msgid", 2)[2]


def test_compiled_catalog_is_used():
    from pretix_mobupay.payment import describe_check

    with translation.override("fr"):
        level, message = describe_check(False, {"status": "ok"})
    assert message == (
        "Environnement de production : connexion vérifiée. Les paiements seront réels."
    )
