"""Production rendering and middleware, with explicit disposable-stack settings."""

import os

from django.core.exceptions import ImproperlyConfigured

if (
    os.environ.get("GOVTIC_PERFORMANCE") != "disposable"
    or os.environ.get("POSTGRES_DB") != "govtic_performance"
):
    raise ImproperlyConfigured("Performance settings require the disposable govtic_performance database")

from config.settings import *  # noqa: E402,F403

DEBUG = False
ENABLE_ALL_MODULES_BY_DEFAULT = True  # The benchmark includes unreleased workflows.
PRODUCTION_CHECKS = False  # The isolated HTTP fixture has no production TLS/directory.
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_SSL_REDIRECT = False
SECURE_HSTS_SECONDS = 0
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = "mailpit"
EMAIL_PORT = 1025
EMAIL_USE_TLS = False
EMAIL_HOST_USER = ""
EMAIL_HOST_PASSWORD = ""
EMAIL_TIMEOUT = 10
