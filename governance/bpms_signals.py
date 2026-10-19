"""Signals of executable process instances: a closed platform task wakes its token, and a changed task of a
planned instance reprojects it."""

from django.db.models.signals import post_save, pre_save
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


PLANNING = ("status", "start_date", "due_date", "assignee_id")


def _planning(task):
    return tuple(getattr(task, name) for name in PLANNING)


@receiver(pre_save, sender="work.Task")
def remember_planning(sender, instance, raw=False, **kwargs) -> None:
    # ponytail: one query per save of a planned instance's task; read the loaded values instead if it shows.
    if not raw and instance.pk and instance.source_snapshot.get("instance"):
        instance._planning = type(instance).objects.filter(pk=instance.pk).values_list(*PLANNING).first()


@receiver(post_save, sender="work.Task")
def reproject_process_instance(sender, instance, created=False, raw=False, **kwargs) -> None:
    """A planned instance's task whose status, dates or assignee changed reprojects it; one the engine creates
    is dated from the plan already."""
    if raw or created or instance.source_type != "governance.processtoken":
        return
    planned_instance = instance.source_snapshot.get("instance")
    if planned_instance and getattr(instance, "_planning", None) != _planning(instance):
        from governance.services.bpms_plan import schedule_reprojection

        schedule_reprojection(planned_instance)
