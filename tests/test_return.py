import requests
from django.contrib.messages import get_messages
from django_scopes import scopes_disabled
from pretix.base.models import Order, OrderPayment

from .conftest import API, opened, remote_payment

PAYMENT_URL = API + "/api/v1/payments/pay_1"


def return_url(provider, payment, status=None):
    with scopes_disabled():
        url = provider.return_url(payment)
    # Ce que Mobupay ajoute au retour, en remplacant un parametre du meme nom.
    if status:
        url += "?status=%s&paymentId=pay_1&reference=MBP-0001" % status
    return url.replace("http://example.com", "")


def order_url(payment):
    order = payment.order
    return "/mobulia/concert/order/%s/%s/" % (order.code, order.secret)


def test_return_after_payment_shows_the_paid_order(client, provider, payment, api):
    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="captured"))
    response = client.get(return_url(provider, payment, "captured"))
    assert response.status_code == 302
    assert response["Location"] == order_url(payment) + "?paid=yes"
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.STATUS_PAID


def test_wrong_hash_is_not_found(client, provider, payment):
    opened(payment)
    url = return_url(provider, payment).replace(
        payment.order.tagged_secret("plugins:pretix_mobupay"), "0" * 64
    )
    assert client.get(url).status_code == 404


def test_status_parameter_alone_confirms_nothing(client, provider, payment, api):
    # Mobupay annonce « captured » au retour, mais la relecture ne le voit pas encore :
    # le client patiente, rien n'est confirme.
    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="pending"))
    response = client.get(return_url(provider, payment, "captured"))
    assert response["Location"] == order_url(payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
    payment.order.refresh_from_db()
    assert payment.order.status == Order.STATUS_PENDING


def test_customer_who_gave_up_can_try_again(client, provider, payment, api):
    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="pending"))
    response = client.get(return_url(provider, payment, "cancelled"))
    assert response["Location"] == order_url(payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED
    # Le message part dans la langue de la boutique (francais ici).
    texts = [str(m) for m in get_messages(response.wsgi_request)]
    assert (
        "Votre paiement n'a pas abouti. Vous pouvez réessayer depuis la page de votre commande."
        in texts
    )


def test_expired_session_cancels_the_payment(client, provider, payment, api):
    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="expired"))
    client.get(return_url(provider, payment))
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CANCELED


def test_unreachable_mobupay_still_shows_the_order(client, provider, payment, api):
    opened(payment)
    api.add("GET", PAYMENT_URL, body=requests.exceptions.ConnectTimeout("t"))
    response = client.get(return_url(provider, payment, "captured"))
    assert response["Location"] == order_url(payment)
    payment.refresh_from_db()
    # Le parametre annonce un paiement abouti : le client patiente.
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING


def test_confirmed_payment_is_not_read_again(client, provider, payment, api):
    opened(payment)
    with scopes_disabled():
        payment.confirm()
    response = client.get(return_url(provider, payment, "captured"))
    assert response["Location"] == order_url(payment) + "?paid=yes"
    assert len(api.calls) == 0


def test_success_on_return_makes_the_customer_wait(client, provider, payment, api):
    # `status=success` est ce que la vraie page de test ajoute au retour : la relecture
    # ne voit pas encore le paiement, le client patiente au lieu de payer deux fois.
    opened(payment)
    api.add("GET", PAYMENT_URL, json=remote_payment(payment, status="pending"))
    response = client.get(return_url(provider, payment, "success"))
    assert response["Location"] == order_url(payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
