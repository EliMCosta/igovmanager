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


_OBSERVED_PAIRS: frozenset[tuple[str, str]] | None = None


def _observed_pairs() -> frozenset[tuple[str, str]]:
    global _OBSERVED_PAIRS
    if _OBSERVED_PAIRS is None:
        from governance.services import bpms_engine, process_execution

        _OBSERVED_PAIRS = frozenset(process_execution.OBSERVED) | frozenset(bpms_engine.TRIGGER_EVENTS)
    return _OBSERVED_PAIRS


def _dispatch_observers(event, *, skip_bpms: bool = False) -> None:
    from governance.services import bpms_engine, process_execution

    pair = (event.object_type, event.action)
    for observed, observe in (
        (process_execution.OBSERVED, process_execution.observe),
        (bpms_engine.TRIGGER_EVENTS, bpms_engine.observe),
    ):
        if skip_bpms and observe is bpms_engine.observe:
            continue
        if pair not in observed:
            continue
        try:
            with transaction.atomic():
                observe(event)
        except Exception:
            logger.exception("Audit observer %s failed for event %s.", observe.__module__, event.pk)


def observe_audit(event) -> None:
    """Governance's one audit observer: execution monitoring and the processes the event starts.

    Matching observers persist their work in the writer's transaction. An unrelated write skips
    savepoints completely.
    """
    from governance.services import bpms_engine

    if (event.object_type, event.action) not in _observed_pairs():
        return
    engine_writing = bool(bpms_engine.ENGINE_WRITING.get())
    _dispatch_observers(event, skip_bpms=engine_writing)


observe_audit.watches = _observed_pairs
