"""Restore disposable PostgreSQL fixtures without mutating immutable audit events."""

from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

from django.core import management
from django.core.serializers import json as json_serializer
from django.db.models.signals import m2m_changed


class PreciseSnapshotEncoder(json_serializer.DjangoJSONEncoder):
    def default(self, value):
        if isinstance(value, datetime):
            # Django's usual JSON encoder truncates to milliseconds. Audit hashes
            # include all microseconds, so snapshots must preserve that precision.
            return value.isoformat()
        return super().default(value)


@contextmanager
def preserve_serialized_state(connection):
    creation = connection.creation
    serialize = creation.serialize_db_to_string
    deserialize = creation.deserialize_db_from_string

    def snapshot():
        with patch.object(json_serializer, "DjangoJSONEncoder", PreciseSnapshotEncoder):
            return serialize()

    def restore(data):
        # The first transactional test still has migrated rows. Restore into an
        # empty DB instead of issuing UPDATEs that append-only guards reject.
        if not connection.settings_dict["NAME"].startswith("test_govtic_"):
            raise RuntimeError("Serialized restore requires a disposable test database")
        management.call_command(
            "flush",
            verbosity=0,
            interactive=False,
            database=connection.alias,
            reset_sequences=False,
            inhibit_post_migrate=True,
        )
        # Fixture saves carry raw=True, but Django's M2M callbacks have no raw
        # flag. Replaying them would append new events before the saved chain
        # is loaded. Restore the saved relations without business callbacks;
        # database guards stay enabled, and signals resume before the test.
        from core import audit_writes

        audited = audit_writes.audited
        with (
            patch.object(m2m_changed, "send", return_value=[]),
            patch.object(
                audit_writes,
                "audited",
                lambda model: not model._meta.auto_created and audited(model),
            ),
        ):
            return deserialize(data)

    with (
        patch.object(connection, "_govtic_snapshot_restore_active", True, create=True),
        patch.object(creation, "serialize_db_to_string", snapshot),
        patch.object(creation, "deserialize_db_from_string", restore),
    ):
        yield
