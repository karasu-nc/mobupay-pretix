"""Reglages pretix de l'instance locale de demonstration : les courriels s'affichent
dans la console au lieu de partir vers un serveur SMTP qui n'existe pas."""

from pretix.settings import *  # noqa: F401,F403

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
EMAIL_CUSTOM_SMTP_BACKEND = EMAIL_BACKEND
