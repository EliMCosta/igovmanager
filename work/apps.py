from django.apps import AppConfig


class WorkConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "work"

    def ready(self) -> None:
        from . import (
            signals,  # noqa: F401
            source_adapters,  # noqa: F401
        )
