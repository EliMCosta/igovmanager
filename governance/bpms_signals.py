"""Signals of executable process instances: a closed platform task wakes its token, and a changed task of a
planned instance reprojects it."""

from django.db.models.signals import post_save
from django.dispatch import receiver

from core.models import BackgroundJob


@receiver(post_save, sender="work.Task")
def signal_process_token(sender, instance, raw=False, **kwargs) -> None:
    """Only enqueues the engine job; the job reads and moves the instance. A planned step's task, closed before
    its token arrived (its instance ended), has no token to wake."""
    if (
        raw
        or instance.source_type != "governance.processtoken"
        or not instance.is_terminal
        or instance.source_snapshot.get("planned")
    ):
        return
    # Each closure is its own signal: a task reopened and completed again moves its token.
    closed = instance.closed_at.isoformat() if instance.closed_at else ""
    BackgroundJob.enqueue(
        "bpms.signal",
        {"kind": "task", "token": instance.source_object_id, "status": instance.status},
        unique_key=f"bpms-task:{instance.source_object_id}:{closed}",
    )


@receiver(post_save, sender="work.Task")
def reproject_process_instance(sender, instance, created=False, raw=False, **kwargs) -> None:
    # Created by the engine, which dates it from the plan.
    if raw or created or instance.source_type != "governance.processtoken":
        return
    if planned_instance := instance.source_snapshot.get("instance"):
        from governance.services.bpms_plan import schedule_reprojection

        schedule_reprojection(planned_instance)
