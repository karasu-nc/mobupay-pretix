from django_scopes import scopes_disabled
from pretix.celery_app import app


@app.task()
@scopes_disabled()
def poll_pending_payments():
    """Reprise des paiements dont le webhook ne s'est pas vu.

    Tache Celery, pas appel direct : elle fait des appels reseau, et la tache periodique
    de pretix enchaine tous les plugins dans un seul processus. Sans Celery, pretix
    l'execute sur place, bornee par le budget de `poll_pending`.
    """
    from .sync import poll_pending

    return poll_pending()
