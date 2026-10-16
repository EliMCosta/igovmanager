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

        if observe_audit not in audit_observers:
            audit_observers.append(observe_audit)


def observe_audit(event) -> None:
    """Governance's one audit observer (one savepoint per audited write): execution monitoring,
    then the processes the event starts."""
    from governance.services import bpms_engine, process_execution

    process_execution.observe(event)
    bpms_engine.observe(event)
