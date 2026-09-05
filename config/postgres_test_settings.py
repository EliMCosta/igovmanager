"""PostgreSQL regression tests against an explicitly configured disposable database."""

import os

from django.core.exceptions import ImproperlyConfigured

from .test_settings import *  # noqa: F403

for variable in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_TEST_DB"):
    if not os.environ.get(variable):
        raise ImproperlyConfigured(f"{variable} is required for PostgreSQL tests")
if not os.environ["POSTGRES_TEST_DB"].startswith("test_govtic_"):
    raise ImproperlyConfigured("POSTGRES_TEST_DB must start with test_govtic_")

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "postgres",
        "HOST": os.environ["POSTGRES_HOST"],
        "PORT": os.environ["POSTGRES_PORT"],
        "USER": os.environ["POSTGRES_USER"],
        "PASSWORD": os.environ["POSTGRES_PASSWORD"],
        "CONN_MAX_AGE": 0,
        "OPTIONS": {"connect_timeout": 5},
        "TEST": {"NAME": os.environ["POSTGRES_TEST_DB"]},
    }
}
