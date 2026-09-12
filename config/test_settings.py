from .settings import *  # noqa: F403

PRODUCTION_CHECKS = False

# Unit tests render templates without a collected production asset manifest.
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

GLPI_ALLOWED_ORIGINS = {"https://glpi.example"}
