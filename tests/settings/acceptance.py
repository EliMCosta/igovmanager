import os

from django.core.exceptions import ImproperlyConfigured

if os.environ.get("ACCEPTANCE_MODE") != "true":
    raise ImproperlyConfigured("Acceptance settings require ACCEPTANCE_MODE=true")

from config.settings import *  # noqa: E402,F403

INSTALLED_APPS = [*INSTALLED_APPS, "tests.support.apps.TestSupportConfig"]  # noqa: F405
