from django.apps import AppConfig


class GovernanceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "governance"

    def ready(self) -> None:
        from . import (  # noqa: F401
            bpms_signals,
            flow_types,
            release_signals,
            service_management_signals,
            signals,
        )

        flow_types.register()

        from core.audit import audit_observers
        from governance.services.bpms_engine import observe as start_triggered_processes
        from governance.services.process_execution import observe

        for observer in (observe, start_triggered_processes):
            if observer not in audit_observers:
                audit_observers.append(observer)
