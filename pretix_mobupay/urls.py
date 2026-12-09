from django.urls import include, re_path
from pretix.multidomain import event_url

from .views import ReturnView, StoreView, VerifyConnectionView, webhook

# `require_live=False` : une notification, ou le retour d'un client qui vient de payer,
# doivent aboutir meme si la boutique a ete mise hors ligne entre-temps.
event_patterns = [
    re_path(
        r"^mobupay/",
        include(
            [
                event_url(r"^webhook/$", webhook, name="webhook", require_live=False),
                event_url(
                    r"^return/(?P<order>[^/]+)/(?P<hash>[^/]+)/(?P<payment>[0-9]+)/$",
                    ReturnView.as_view(),
                    name="return",
                    require_live=False,
                ),
            ]
        ),
    ),
]

urlpatterns = [
    re_path(
        r"^control/event/(?P<organizer>[^/]+)/(?P<event>[^/]+)/mobupay/verify/$",
        VerifyConnectionView.as_view(),
        name="verify",
    ),
    re_path(
        r"^control/organizer/(?P<organizer>[^/]+)/mobupay/stores/$",
        StoreView.as_view(),
        name="store",
    ),
]
