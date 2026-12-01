import os

from django.core.exceptions import ImproperlyConfigured

if os.environ.get("ACCEPTANCE_MODE") != "true":
    raise ImproperlyConfigured("Acceptance settings require ACCEPTANCE_MODE=true")

from config.settings import *  # noqa: E402,F403

INSTALLED_APPS = [*INSTALLED_APPS, "tests.support.apps.TestSupportConfig"]  # noqa: F405

# The base module derives the local-HTTP choices (cookies, LDAP, object storage) from
# DJANGO_DEBUG=true. Turn DEBUG off afterwards so errors render as in production: the
# application 404/500 pages instead of Django's technical pages with the URL map.
DEBUG = False
ENABLE_ALL_MODULES_BY_DEFAULT = True  # The acceptance fixtures exercise the full catalog.
