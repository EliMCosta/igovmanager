import hashlib
import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import AuditEvent


def verify_chain(*, expected_id=None, expected_hash=None):
    previous = ""
    count = 0
    last_id = 0
    checkpoint_seen = expected_id in {None, 0}
    # Fix the upper bound so concurrent appends do not move the verification goal.
    end_id = AuditEvent.objects.order_by("-id").values_list("id", flat=True).first() or 0
    for event in AuditEvent.objects.filter(id__lte=end_id).order_by("id").iterator(chunk_size=1000):
        payload = {
            "occurred_at": event.occurred_at.isoformat(),
            "actor": event.actor_identifier,
            "action": event.action,
            "object_type": event.object_type,
            "object_id": event.object_id,
            "source": event.source,
            "request_id": str(event.request_id or ""),
            "before": event.before,
            "after": event.after,
            "metadata": event.metadata,
            "previous_hash": event.previous_hash,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        if event.previous_hash != previous or event.entry_hash != digest:
            raise CommandError(f"Audit integrity failure at event {event.id}")
        if event.id == expected_id:
            if event.entry_hash != expected_hash:
                raise CommandError("Audit checkpoint hash mismatch")
            checkpoint_seen = True
        previous, last_id = event.entry_hash, event.id
        count += 1
    if not checkpoint_seen or (expected_id == 0 and expected_hash not in {None, ""}):
        raise CommandError("Audit checkpoint missing")
    return {
        "status": "ok",
        "count": count,
        "head_id": last_id,
        "head_hash": previous,
        "verified_at": timezone.now().isoformat(),
    }


class Command(BaseCommand):
    help = "Verify every audit hash and optionally an independently retained checkpoint."

    def add_arguments(self, parser):
        parser.add_argument("--expected-id", type=int)
        parser.add_argument("--expected-hash")

    def handle(self, *args, **options):
        if (options["expected_id"] is None) != (options["expected_hash"] is None):
            raise CommandError("Supply both checkpoint arguments")
        self.stdout.write(
            json.dumps(
                verify_chain(expected_id=options["expected_id"], expected_hash=options["expected_hash"])
            )
        )
