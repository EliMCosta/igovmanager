from django.apps import AppConfig


class WorkConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "work"

    def ready(self) -> None:
        from django.db.models.signals import post_save, pre_save

        from governance.services.execution_authority import guard_source_save, record_source_save

        from . import (
            catalog_signals,  # noqa: F401
            release_services,  # noqa: F401
            signals,  # noqa: F401
            source_adapters,  # noqa: F401
        )

        pre_save.connect(guard_source_save, dispatch_uid="work.source_execution", weak=False)

        post_save.connect(record_source_save, dispatch_uid="work.source_started", weak=False)
