import os

# Explicit disposable-test credentials; application startup is tested in isolated subprocesses.
os.environ.setdefault("DJANGO_DEBUG", "true")
os.environ.setdefault("DJANGO_SECRET_KEY", "test-suite-signing-key-with-no-runtime-use")
os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEYS", "dGVzdC1vbmx5LWtleS0zMi1ieXRlcy1sb25nISEhISE=")

from config.settings import *  # noqa: F403

PRODUCTION_CHECKS = False
CACHE_EPOCHS_TTL_SECONDS = 0
ENABLE_ALL_MODULES_BY_DEFAULT = True  # The full regression suite exercises unreleased modules too.

# PDF rendering logs progress and unsupported-CSS notes for every report; keep test output readable.
LOGGING = {
    **LOGGING,  # noqa: F405
    "loggers": {"weasyprint": {"level": "ERROR"}, "fontTools": {"level": "WARNING"}},
}

# Test assertions match untranslated (English) message strings.
LANGUAGE_CODE = "en"

# Portable tests render templates without a collected production asset manifest.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}

# Use a fast password hasher for disposable test users.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

GLPI_ALLOWED_ORIGINS = {"https://glpi.example"}

INSTALLED_APPS = [*INSTALLED_APPS, "tests.support.apps.TestSupportConfig"]  # noqa: F405
