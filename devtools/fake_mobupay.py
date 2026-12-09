"""Simulateur local de l'API Mobupay, pour developper et tester le plugin sans compte.

Il reproduit le contrat que le plugin consomme : sessions de paiement, page hebergee,
webhooks signes (V2), relecture d'un paiement, remboursements, secret de signature,
etat du module Facturation. Il ne fait PAS reference sur le comportement exact de
l'API : il sert a derouler le parcours de bout en bout sur un poste de developpement,
et la recette se fait ensuite avec une cle `sk_test_` sur l'environnement de test de
Mobupay.

    python devtools/fake_mobupay.py [--port 8765] [--no-webhooks] [--delay 1]

Puis, dans les reglages Mobupay de l'evenement pretix : « Base API » =
http://localhost:8765, et des cles `sk_live_...` / `sk_test_...` quelconques.

`--no-webhooks` simule des notifications perdues : la commande doit alors se confirmer
au retour du client, ou par la reprise periodique (`python -m pretix runperiodic`).

Bibliotheque standard uniquement.
"""

import argparse
import functools
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

#: Parite fixe du franc Pacifique : 1 EUR = 119,33174 XPF.
XPF_PER_EUR = 119.33174
SESSION_TTL = timedelta(minutes=30)
#: Langues de page acceptees par l'environnement de test reel le 2026-10-20 ; les autres
#: sont refusees ici par prudence.
VERIFIED_LANGUAGES = ("fr", "en", "de")

STATE = {"payments": {}, "sessions": {}, "idempotency": {}}
LOCK = threading.Lock()
OPTIONS = {"webhooks": True, "delay": 1.0}
#: Journal visible meme quand la sortie n'est pas un terminal (lancement en tache de fond).
print = functools.partial(print, flush=True)  # noqa: A001


def now():
    return datetime.now(timezone.utc)


def secret_for(key):
    return "whsec_fake_test" if key.startswith("sk_test_") else "whsec_fake_live"


def eur_cents(amount, currency):
    if currency == "EUR":
        return amount
    return int(round(amount / XPF_PER_EUR * 100))


def money(amount, currency):
    if currency == "XPF":
        return "{:,} XPF".format(amount).replace(",", " ")
    return "{:.2f} €".format(amount / 100).replace(".", ",")


# ── Webhooks ────────────────────────────────────────────────────────────────


def send_webhook(payment, event_type, extra=None):
    if not OPTIONS["webhooks"]:
        print("[webhook] perdu volontairement (--no-webhooks) :", event_type)
        return
    data = {
        "paymentId": payment["id"],
        "externalId": payment["externalId"],
        "status": payment["status"],
        "amount": eur_cents(payment["amount"], payment["currency"]),
        "currency": "EUR",
        "grossAmount": payment["amount"],
        "originalCurrency": payment["currency"],
        "order": {"reference": payment["reference"]},
        "store": payment["store"],
    }
    data.update(extra or {})
    event = {
        "id": "evt_" + secrets.token_hex(8),
        "type": event_type,
        "createdAt": now().isoformat(),
        "data": data,
    }
    body = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret_for(payment["apiKey"]).encode(),
        timestamp.encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()

    def deliver():
        time.sleep(OPTIONS["delay"])
        request = urllib.request.Request(
            payment["notificationUrl"],
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Mobupay-Timestamp": timestamp,
                "X-Mobupay-Signature-V2": signature,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                print("[webhook]", event_type, "->", response.status)
        except Exception as exc:  # noqa: BLE001 -- simulateur : on journalise
            print("[webhook]", event_type, "-> echec :", exc)

    threading.Thread(target=deliver, daemon=True).start()


# ── API ─────────────────────────────────────────────────────────────────────


def payment_view(payment):
    body = {
        "id": payment["id"],
        "status": payment["status"],
        "externalId": payment["externalId"],
        "amountCents": eur_cents(payment["amount"], payment["currency"]),
        "currency": "EUR",
        "originalCurrency": payment["currency"],
        "languageCode": payment["languageCode"],
        "createdAt": payment["createdAt"],
        "store": payment["store"],
    }
    if payment["currency"] != "EUR":
        body["originalAmount"] = str(payment["amount"])
    return body


def invalid(fields, code="VALIDATION_ERROR"):
    return 400, {
        "message": "La requête est invalide.",
        "code": code,
        "fields": [{"field": f, "message": m} for f, m in fields],
    }


def create_session(key, body, idempotency_key):
    if idempotency_key and (key, idempotency_key) in STATE["idempotency"]:
        return 200, STATE["idempotency"][(key, idempotency_key)]
    order = body.get("order") or {}
    errors = []
    if not order.get("reference"):
        errors.append(("order.reference", "obligatoire"))
    amount = order.get("amount")
    if not isinstance(amount, int) or amount <= 0:
        errors.append(("order.amount", "entier strictement positif attendu"))
    if order.get("currency") not in ("EUR", "XPF"):
        errors.append(("order.currency", "EUR ou XPF attendu"))
    for field in ("redirectUrl", "notificationUrl"):
        if not body.get(field):
            errors.append((field, "obligatoire"))
    if errors:
        return invalid(errors)
    language = body.get("languageCode") or "fr"
    if str(language).split("-")[0].lower() not in VERIFIED_LANGUAGES:
        # Comme l'API reelle (recette du 2026-10-20) : le prestataire de carte refuse un
        # code inconnu, et la creation de la session echoue.
        return 502, {
            "message": "Failed to create checkout session with payment provider"
        }
    items = order.get("items")
    if items:
        total = sum(
            int(i["unitPrice"]) * int(i["quantity"]) - int(i.get("discount", 0))
            for i in items
        ) - int(order.get("discount", 0))
        if total != amount:
            return invalid(
                [
                    (
                        "order.items",
                        "la somme des lignes (%s) differe du montant" % total,
                    )
                ],
                "ORDER_AMOUNT_MISMATCH",
            )
    payment_id = "pay_" + secrets.token_hex(6)
    session_id = "ses_" + secrets.token_hex(6)
    payment = {
        "id": payment_id,
        "sessionId": session_id,
        "apiKey": key,
        "status": "pending",
        "amount": amount,
        "currency": order["currency"],
        "reference": order["reference"],
        "receipt": "MBP-%06d" % (len(STATE["payments"]) + 1),
        "externalId": body.get("externalId") or "",
        "redirectUrl": body["redirectUrl"],
        "notificationUrl": body["notificationUrl"],
        "order": order,
        "email": body.get("email"),
        "languageCode": language,
        "storeId": body.get("storeId"),
        "store": store_of(body.get("storeId")),
        "refunds": [],
        "createdAt": now().isoformat(),
        "expiresAt": (now() + SESSION_TTL).isoformat(),
    }
    STATE["payments"][payment_id] = payment
    STATE["sessions"][session_id] = payment_id
    response = {
        "paymentId": payment_id,
        "sessionId": session_id,
        "checkoutUrl": "%s/checkout?session=%s" % (OPTIONS["base"], session_id),
        "token": secrets.token_hex(8),
        "status": "pending",
        "expiresAt": payment["expiresAt"],
        "store": payment["store"],
    }
    if idempotency_key:
        STATE["idempotency"][(key, idempotency_key)] = response
    print("[session]", payment_id, money(amount, order["currency"]), order["reference"])
    return 201, response


def store_of(store_id):
    """Boutique du compte : `storeId` donne (code ou `sto_…`), sinon celle par defaut."""
    store_id = (store_id or "").strip() or "DEFAULT"
    if store_id.lower().startswith("sto_"):
        return {"id": store_id, "code": "", "name": store_id}
    code = store_id.upper()
    return {"id": "sto_" + code.lower(), "code": code, "name": "Boutique " + code}


def refund(payment, amount, reason, source):
    refunded = sum(r["amount"] for r in payment["refunds"])
    remaining = payment["amount"] - refunded
    if payment["status"] not in ("captured", "partially_refunded"):
        return 409, {
            "message": "Ce paiement n'est pas remboursable.",
            "code": "NOT_REFUNDABLE",
        }
    amount = remaining if amount is None else int(amount)
    if amount <= 0 or amount > remaining:
        return 400, {
            "message": "Montant supérieur au solde remboursable.",
            "code": "AMOUNT",
        }
    entry = {"id": "ref_" + secrets.token_hex(8), "amount": amount, "reason": reason}
    payment["refunds"].append(entry)
    full = amount == remaining
    payment["status"] = "refunded" if full else "partially_refunded"
    send_webhook(
        payment,
        "payment.refunded" if full else "payment.partially_refunded",
        {
            "refundId": entry["id"],
            "refundOriginalAmount": amount,
            "refundAmount": eur_cents(amount, payment["currency"]),
        },
    )
    print("[refund]", entry["id"], money(amount, payment["currency"]), "(%s)" % source)
    return 200, {
        "id": entry["id"],
        "status": "completed",
        "originalAmount": amount,
        "originalCurrency": payment["currency"],
    }


# ── Page hebergee et espace marchand ────────────────────────────────────────

PAGE = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>
body{{font-family:system-ui,sans-serif;background:#f3f6f8;margin:0;color:#14323d}}
main{{max-width:560px;margin:32px auto;background:#fff;border-radius:14px;padding:28px;
box-shadow:0 2px 12px rgba(0,0,0,.08)}}
.banner{{background:#fff3cd;color:#664d03;padding:8px 12px;border-radius:8px;font-size:14px}}
h1{{font-size:22px}} table{{width:100%;border-collapse:collapse;font-size:14px}}
td,th{{padding:6px 4px;border-bottom:1px solid #e3e8eb;text-align:left}}
td.n,th.n{{text-align:right}} .total{{font-size:20px;font-weight:600;margin:16px 0}}
button{{font-size:16px;padding:12px 18px;border-radius:8px;border:0;margin:6px 6px 0 0;cursor:pointer}}
.pay{{background:#0f9fa8;color:#fff}} .decline{{background:#c0392b;color:#fff}}
.cancel{{background:#dfe6e9}} form{{display:inline}}
</style></head><body><main>{content}</main></body></html>"""


def checkout_page(payment):
    if payment["status"] != "pending":
        return PAGE.format(
            title="Paiement",
            content="<h1>Lien expiré</h1><p>Cette page de paiement n'est plus active "
            "(statut : %s).</p>" % html.escape(payment["status"]),
        )
    rows = "".join(
        "<tr><td>%s</td><td class=n>%s</td><td class=n>%s</td></tr>"
        % (
            html.escape(str(i.get("product"))),
            i.get("quantity"),
            money(
                int(i["unitPrice"]) * int(i["quantity"]) - int(i.get("discount", 0)),
                payment["currency"],
            ),
        )
        for i in payment["order"].get("items") or []
    )
    table = (
        "<table><tr><th>Article</th><th class=n>Qté</th><th class=n>Montant</th></tr>%s</table>"
        % rows
        if rows
        else ""
    )
    buttons = "".join(
        '<form method="post" action="/checkout/%s/%s"><button class="%s">%s</button></form>'
        % (payment["sessionId"], action, action, label)
        for action, label in (
            ("pay", "Payer"),
            ("decline", "Carte refusée"),
            ("cancel", "Abandonner"),
        )
    )
    buyer = payment["order"].get("buyer") or {}
    who = " ".join(filter(None, (buyer.get("firstName"), buyer.get("lastName"))))
    content = (
        '<p class="banner">SIMULATEUR LOCAL — aucun paiement réel, aucune carte demandée.</p>'
        "<h1>Commande %s</h1>%s%s<p class=total>%s</p>%s"
        % (
            html.escape(payment["reference"]),
            "<p>Client : %s</p>" % html.escape(who) if who else "",
            table,
            money(payment["amount"], payment["currency"]),
            buttons,
        )
    )
    return PAGE.format(title="Paiement — simulateur Mobupay", content=content)


def merchant_page():
    rows = []
    for p in sorted(
        STATE["payments"].values(), key=lambda p: p["createdAt"], reverse=True
    ):
        refunded = sum(r["amount"] for r in p["refunds"])
        actions = ""
        if p["status"] in ("captured", "partially_refunded"):
            actions += (
                '<form method="post" action="/_merchant/%s/refund">'
                '<input name="amount" size="6" placeholder="montant">'
                "<button class=cancel>Rembourser</button></form>" % p["id"]
            )
        if p["status"] == "pending":
            actions += (
                '<form method="post" action="/_merchant/%s/expire">'
                "<button class=cancel>Faire expirer</button></form>" % p["id"]
            )
        rows.append(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td class=n>%s</td>"
            "<td class=n>%s</td><td>%s</td></tr>"
            % (
                p["id"],
                html.escape(p["reference"]),
                p["status"],
                money(p["amount"], p["currency"]),
                money(refunded, p["currency"]) if refunded else "",
                actions,
            )
        )
    content = (
        '<p class="banner">SIMULATEUR LOCAL — espace marchand</p><h1>Paiements</h1>'
        "<table><tr><th>Paiement</th><th>Référence</th><th>Statut</th>"
        "<th class=n>Montant</th><th class=n>Remboursé</th><th></th></tr>%s</table>"
        % "".join(rows)
    )
    return PAGE.format(title="Espace marchand — simulateur Mobupay", content=content)


def with_return_params(url, params):
    """Ajoute les parametres de retour en REMPLACANT ceux du meme nom, comme Mobupay."""
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


class Handler(BaseHTTPRequestHandler):
    server_version = "FakeMobupay/1.0"

    def log_message(self, fmt, *args):
        print("[http]", self.command, self.path, "->", args[1] if len(args) > 1 else "")

    # -- utilitaires

    def _send(self, status, body, content_type="application/json"):
        payload = (
            json.dumps(body, ensure_ascii=False).encode()
            if content_type == "application/json"
            else body.encode()
        )
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def _key(self):
        auth = self.headers.get("Authorization", "")
        key = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
        if not key.startswith(("sk_live_", "sk_test_")) or "revoked" in key:
            self._send(401, {"message": "Clé API invalide.", "code": "UNAUTHORIZED"})
            return None
        return key

    def _json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def _form(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        return dict(urllib.parse.parse_qsl(raw))

    # -- routes

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        parts = [p for p in url.path.split("/") if p]
        with LOCK:
            if url.path == "/":
                return self._send(200, merchant_page(), "text/html")
            if url.path == "/checkout":
                session = dict(urllib.parse.parse_qsl(url.query)).get("session", "")
                payment = STATE["payments"].get(STATE["sessions"].get(session, ""))
                if payment is None:
                    return self._send(404, "<h1>Lien expiré</h1>", "text/html")
                return self._send(200, checkout_page(payment), "text/html")
            if url.path == "/api/v1/webhooks/signing-secret":
                key = self._key()
                if key:
                    self._send(200, {"webhookSecret": secret_for(key)})
                return None
            if url.path == "/api/v1/billing/settings":
                if self._key():
                    self._send(
                        200,
                        {"moduleState": "ouverte", "enabled": True, "issuable": True},
                    )
                return None
            if parts[:3] == ["api", "v1", "payments"] and len(parts) == 4:
                if not self._key():
                    return None
                payment = STATE["payments"].get(parts[3])
                if payment is None:
                    return self._send(
                        404, {"message": "Paiement introuvable.", "code": "NOT_FOUND"}
                    )
                return self._send(200, payment_view(payment))
        return self._send(404, {"message": "Not found"})

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        parts = [p for p in url.path.split("/") if p]
        with LOCK:
            if url.path == "/api/v1/payments/sessions":
                key = self._key()
                if not key:
                    return None
                status, body = create_session(
                    key, self._json(), self.headers.get("Idempotency-Key")
                )
                return self._send(status, body)
            if (
                parts[:3] == ["api", "v1", "payments"]
                and len(parts) == 5
                and parts[4] == "refund"
            ):
                if not self._key():
                    return None
                payment = STATE["payments"].get(parts[3])
                if payment is None:
                    return self._send(404, {"message": "Paiement introuvable."})
                body = self._json()
                status, response = refund(
                    payment, body.get("amountCents"), body.get("reason"), "API"
                )
                return self._send(status, response)
            if parts[:1] == ["checkout"] and len(parts) == 3:
                payment = STATE["payments"].get(STATE["sessions"].get(parts[1], ""))
                if payment is None or payment["status"] != "pending":
                    return self._send(410, "<h1>Lien expiré</h1>", "text/html")
                # (statut du paiement, evenement, `status` ajoute au retour). L'API reelle
                # renvoie `status=success` apres un paiement abouti (recette du
                # 2026-10-20) ; les valeurs d'echec ne sont pas encore constatees.
                outcome = {
                    "pay": ("captured", "payment.captured", "success"),
                    "decline": ("failed", "payment.failed", "failed"),
                    "cancel": ("cancelled", "payment.cancelled", "cancelled"),
                }.get(parts[2])
                if outcome is None:
                    return self._send(404, "<h1>?</h1>", "text/html")
                payment["status"] = outcome[0]
                send_webhook(payment, outcome[1])
                print("[checkout]", payment["id"], "->", outcome[0])
                return self._redirect(
                    with_return_params(
                        payment["redirectUrl"],
                        {
                            "status": outcome[2],
                            "paymentId": payment["id"],
                            "reference": payment["receipt"],
                        },
                    )
                )
            if parts[:1] == ["_merchant"] and len(parts) == 3:
                payment = STATE["payments"].get(parts[1])
                if payment is None:
                    return self._send(404, "<h1>?</h1>", "text/html")
                if parts[2] == "refund":
                    amount = self._form().get("amount") or None
                    refund(
                        payment,
                        int(amount) if amount else None,
                        "espace marchand",
                        "espace marchand",
                    )
                elif parts[2] == "expire" and payment["status"] == "pending":
                    payment["status"] = "expired"
                    send_webhook(payment, "payment.expired")
                return self._redirect("/")
        return self._send(404, {"message": "Not found"})


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--no-webhooks", action="store_true", help="simuler des notifications perdues"
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="delai avant chaque webhook, en secondes",
    )
    args = parser.parse_args()
    OPTIONS.update(
        webhooks=not args.no_webhooks,
        delay=args.delay,
        base="http://%s:%d"
        % ("localhost" if args.host == "127.0.0.1" else args.host, args.port),
    )
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(
        "Simulateur Mobupay sur %s (webhooks : %s)"
        % (OPTIONS["base"], "oui" if OPTIONS["webhooks"] else "non")
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
