from collections import Counter

from django.db import migrations, models


CONTENT = ("name", "objective", "procedure", "expected_result")


def content_signature(code, snapshot, content):
    return (code, *(snapshot.get(field, value) for field, value in zip(CONTENT, content, strict=True)))


def reconcile_copies(apps, schema_editor):
    db = schema_editor.connection.alias
    baselines = apps.get_model("compliance", "BaselineRevision").objects.using(db)
    tests = apps.get_model("compliance", "ControlTest").objects.using(db)
    approvals = apps.get_model("compliance", "ControlTestRevision").objects.using(db)
    reuses = apps.get_model("compliance", "ProcedureReuse").objects.using(db)
    audit_events = apps.get_model("core", "AuditEvent").objects.using(db)
    test_events = audit_events.filter(object_type="compliance.controltest")
    inherited = {}
    control_code = "program_control__control__code"

    for baseline in baselines.order_by("created_at", "pk").iterator():
        # The copier used the program's then-active baseline, or its adopted parent on first use.
        source_id = (
            baselines.filter(
                program_id=baseline.program_id,
                revision__lt=baseline.revision,
                activated_at__lte=baseline.created_at,
            )
            .order_by("-activated_at", "-revision")
            .values_list("pk", flat=True)
            .first()
        ) or baseline.parent_revision_id
        if not source_id:
            continue
        source = tests.filter(program_control__baseline_id=source_id, created_at__lte=baseline.created_at)
        source_rows = list(source.values_list("pk", control_code, "copy_requires_review", *CONTENT))
        source_snapshots = {}
        # Even drafts need their text at copy time. Use the last snapshot before the
        # copy, or the first subsequent "before" for rows with no earlier audit.
        history = test_events.filter(
            action__in=["CREATE", "UPDATE"], object_id__in=[str(row[0]) for row in source_rows]
        ).order_by("occurred_at", "pk")
        for object_id, occurred_at, before, after in history.values_list(
            "object_id", "occurred_at", "before", "after"
        ).iterator():
            if occurred_at <= baseline.created_at:
                source_snapshots[object_id] = after
            else:
                source_snapshots.setdefault(object_id, before)
        required = {}
        source_content = {}
        for pk, code, flagged, *content in source_rows:
            source_content[pk] = content_signature(code, source_snapshots.get(str(pk), {}), content)
            if pk in inherited or flagged:
                required[pk] = inherited.get(pk, source_content[pk])
        # A reuse can precede a local approval. Replay both as of copy time, so subsequent
        # edits and approvals neither hide a failed copy nor turn a fresh draft into one.
        for test_id, code, *content in (
            reuses.filter(test__in=source, created_at__lte=baseline.created_at)
            .order_by("created_at")
            .values_list(
                "test_id", f"test__{control_code}", *(f"source_revision__{field}" for field in CONTENT)
            )
        ):
            required[test_id] = (code, *content)
        for test_id, code, *content in (
            approvals.filter(test__in=source)
            .filter(
                models.Q(state="APPROVED", approved_at__lte=baseline.created_at)
                | models.Q(
                    state__in=["APPROVED", "LEGACY"],
                    approved_at__isnull=True,
                    created_at__lte=baseline.created_at,
                    pk=models.F("test__approved_revision_id"),
                )
            )
            .order_by("approved_at", "version")
            .values_list("test_id", f"test__{control_code}", *CONTENT)
        ):
            required[test_id] = (code, *content)
        if not required:
            continue

        # Older copies have no source FK. Match the original text and stable SCF code in
        # creation order. Each source procedure accounts for at most one copy in this baseline.
        for pk, signature in required.items():
            if not source_snapshots.get(str(pk)):
                source_content[pk] = signature
        outstanding = Counter(source_content[pk] for pk in required)
        # Indistinguishable source tests may include an unapproved twin. In that case every
        # matching copy needs review, up to the number the previous baseline could have supplied.
        remaining = Counter(value for value in source_content.values() if value in outstanding)
        reused_ids = set(
            reuses.filter(test__program_control__baseline=baseline).values_list("test_id", flat=True)
        )
        copies = list(
            tests.filter(program_control__baseline=baseline)
            .order_by("created_at", "pk")
            .values_list("pk", control_code, "approved_revision_id", *CONTENT)
        )
        baseline_request = (
            audit_events.filter(
                action="CREATE", object_type="compliance.baselinerevision", object_id=str(baseline.pk)
            )
            .values_list("request_id", flat=True)
            .first()
        )
        originals = {
            object_id: (request_id, after)
            for object_id, request_id, after in test_events.filter(
                action="CREATE", object_id__in=[str(row[0]) for row in copies]
            ).values_list("object_id", "request_id", "after")
        }
        unlinked = []
        for pk, code, approved, *content in copies:
            request_id, original = originals.get(str(pk), (None, {}))
            if baseline_request and request_id and baseline_request != request_id:
                continue
            signature = content_signature(code, original, content)
            if remaining[signature]:
                remaining[signature] -= 1
                if pk in reused_ids:
                    outstanding[signature] -= 1
                else:
                    unlinked.append((pk, signature, approved))
        pending = []
        for pk, signature, approved in unlinked:
            if outstanding[signature] > 0:
                inherited[pk] = signature
                if not approved:
                    pending.append(pk)
        tests.filter(pk__in=pending, approved_revision__isnull=True).update(copy_requires_review=True)


class Migration(migrations.Migration):
    dependencies = [("compliance", "0017_controltest_copy_requires_review")]
    operations = [migrations.RunPython(reconcile_copies, migrations.RunPython.noop)]
