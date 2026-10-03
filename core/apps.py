from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self) -> None:
        from .identity import protect_framework_identifiers

        protect_framework_identifiers(self.apps)
        from . import signals  # noqa: F401
        from .audit_writes import install_audit_boundaries

        install_audit_boundaries(self.apps)
        # URL modules register their navigation entries (core.navigation.nav_path) as they load.
        from importlib import import_module

        from django.conf import settings

        import_module(settings.ROOT_URLCONF)
