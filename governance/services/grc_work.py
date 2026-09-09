"""Actionable GRC responsibilities in the existing task inbox."""

from work.adapters import SourceTaskSpec
from work.services import close_source_task, upsert_source_task


def pending_task(instance, *, assignee, title, url, unit_id=None, due_date=None, kind="EXECUTE"):
    if assignee is None:
        return None
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=instance._meta.label_lower,
            source_object_id=str(instance.pk),
            responsibility_key="grc-pending",
            title=title,
            unit_id=str(unit_id) if unit_id else None,
            assignee_id=assignee.pk,
            source_url=url,
            due_date=due_date,
            kind=kind,
            domain="GRC",
        )
    )
    return task


def finish_task(instance):
    close_source_task(source_key=f"{instance._meta.label_lower}:{instance.pk}:grc-pending")
