from django.apps import AppConfig


class GovernanceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "governance"

    def ready(self) -> None:
        from . import flow_types, release_signals, service_management_signals, signals  # noqa: F401

        flow_types.register()

        from core.audit import audit_observers
        from governance.services.process_execution import observe

        if observe not in audit_observers:
            audit_observers.append(observe)
