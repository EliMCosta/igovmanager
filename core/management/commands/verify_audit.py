import hashlib
import json

import orjson
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import AuditEvent


def _entry_digest_matches(payload: dict, expected_hash: str) -> bool:
    """Fast-path SHA-256 check via Rust orjson, falling back to stdlib json for non-ASCII or floats."""
    try:
        raw = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
        if raw.isascii() and b"\x7f" not in raw and hashlib.sha256(raw).hexdigest() == expected_hash:
            return True
    except (TypeError, ValueError):
        pass
    std = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(std).hexdigest() == expected_hash


def _event_payload(event: AuditEvent) -> dict:
    return {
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


def verify_chain(*, expected_id=None, expected_hash=None, from_id=None, from_hash=None):
    if (from_id is None) != (from_hash is None):
        raise CommandError("Supply both --from-id and --from-hash arguments")
    previous = ""
    count = 0
    last_id = 0
    # Fix the upper bound so concurrent appends do not move the verification goal.
    end_id = AuditEvent.objects.order_by("-id").values_list("id", flat=True).first() or 0
    queryset = AuditEvent.objects.filter(id__lte=end_id).order_by("id")
    if from_id is not None:
        if from_id > 0:
            anchor = AuditEvent.objects.filter(id=from_id).first()
            if (
                anchor is None
                or anchor.entry_hash != from_hash
                or not _entry_digest_matches(_event_payload(anchor), from_hash)
            ):
                raise CommandError("Audit start checkpoint mismatch")
            previous = anchor.entry_hash
            last_id = anchor.id
        elif from_hash not in {None, ""}:
            raise CommandError("Audit start checkpoint mismatch")
        queryset = queryset.filter(id__gt=from_id)
    checkpoint_seen = expected_id in {None, 0} or (
        from_id is not None and expected_id == from_id and expected_hash == from_hash
    )
    for event in queryset.iterator(chunk_size=1000):
        payload = _event_payload(event)
        if event.previous_hash != previous or not _entry_digest_matches(payload, event.entry_hash):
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
    help = "Verify audit hashes (full chain or incremental from a retained checkpoint)."

    def add_arguments(self, parser):
        parser.add_argument("--expected-id", type=int)
        parser.add_argument("--expected-hash")
        parser.add_argument("--from-id", type=int)
        parser.add_argument("--from-hash")

    def handle(self, *args, **options):
        if (options["expected_id"] is None) != (options["expected_hash"] is None):
            raise CommandError("Supply both checkpoint arguments")
        if (options["from_id"] is None) != (options["from_hash"] is None):
            raise CommandError("Supply both --from-id and --from-hash arguments")
        self.stdout.write(
            json.dumps(
                verify_chain(
                    expected_id=options["expected_id"],
                    expected_hash=options["expected_hash"],
                    from_id=options["from_id"],
                    from_hash=options["from_hash"],
                )
            )
        )
