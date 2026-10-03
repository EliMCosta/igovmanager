# Runserver backing the self-contained browser specs (/jsi18n/, / and static files).
from tests.settings.sqlite import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / ".test.sqlite3-browser"}}  # noqa: F405
