import logging

from django.apps import AppConfig
from django.db import transaction

logger = logging.getLogger(__name__)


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
    """Governance's one audit observer: execution monitoring and the processes the event starts.

    Each part checks its static (object_type, action) set first, so an unrelated write pays only
    the core savepoint; a matching part runs in its own savepoint, so one part's failure does not
    drop the other's work (``core.audit`` keeps the audit row either way).
    """
    from governance.services import bpms_engine, process_execution

    pair = (event.object_type, event.action)
    for observed, observe in (
        (process_execution.OBSERVED, process_execution.observe),
        (bpms_engine.TRIGGER_EVENTS, bpms_engine.observe),
    ):
        if pair not in observed:
            continue
        try:
            with transaction.atomic():
                observe(event)
        except Exception:
            logger.exception("Audit observer %s failed for event %s.", observe.__module__, event.pk)
