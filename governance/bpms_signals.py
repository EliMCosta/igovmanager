"""Signals of executable process instances: a closed platform task wakes its token."""

from django.db.models.signals import post_save
from django.dispatch import receiver

from core.models import BackgroundJob


@receiver(post_save, sender="work.Task")
def signal_process_token(sender, instance, raw=False, **kwargs) -> None:
    """Only enqueues the engine job; the job reads and moves the instance."""
    if raw or instance.source_type != "governance.processtoken" or not instance.is_terminal:
        return
    # Each closure is its own signal: a task reopened and completed again moves its token.
    closed = instance.closed_at.isoformat() if instance.closed_at else ""
    BackgroundJob.enqueue(
        "bpms.signal",
        {"kind": "task", "token": instance.source_object_id, "status": instance.status},
        unique_key=f"bpms-task:{instance.source_object_id}:{closed}",
    )
