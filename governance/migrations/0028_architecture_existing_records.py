"""Preserve canonical resources; never infer relationships or past approvals."""

from django.db import migrations
from django.utils import timezone


def migrate_records(apps, schema_editor):
    alias = schema_editor.connection.alias
    Element = apps.get_model("governance", "ArchitectureElement")
    Node = apps.get_model("governance", "TopologyNode")
    Revision = apps.get_model("governance", "ICTPlanRevision")
    # Existing ownership is evidence of custodianship only, not verification.
    for node in Node.objects.using(alias).filter(unit__isnull=False).iterator():
        canonical = next(
            (
                getattr(node, name)
                for name in (
                    "service",
                    "product",
                    "application",
                    "configuration_item",
                    "process",
                    "contract",
                    "supplier",
                )
                if getattr(node, f"{name}_id")
            ),
            None,
        )
        owner_id = getattr(canonical, "owner_id", None)
        if not owner_id:
            continue
        Element.objects.using(alias).get_or_create(
            resource_id=node.pk,
            defaults={
                "unit_id": node.unit_id,
                "owner_id": owner_id,
                "code": str(node.pk),
                "title": node.label,
                "kind": "RESOURCE",
                "description": str(getattr(canonical, "description", "") or node.label),
                "source_evidence": f"Existing catalog identity: {node.pk}; imported pending TI verification.",
                "state": "DRAFT",
                "visibility": "RESTRICTED",
                "next_review": timezone.localdate(),
            },
        )
    # Preserve the submitted snapshot and original submission metadata. A new
    # event records why another submission is required under the two gates.
    from core.models import AuditEvent

    for revision in Revision.objects.using(alias).filter(state="REVIEW").iterator():
        Revision.objects.using(alias).filter(pk=revision.pk).update(state="RETURNED")
        AuditEvent.append(
            action="PLANNING_LEGACY_SUBMISSION_RETURNED",
            object_type="governance.ictplanrevision",
            object_id=str(revision.pk),
            source="migration",
            metadata={
                "reason": "Resubmit for committee appraisal and final approval",
                "content_hash": revision.content_hash,
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0027_integrated_architecture_planning"),
        ("core", "0021_architecture_permissions"),
    ]
    operations = [migrations.RunPython(migrate_records, migrations.RunPython.noop)]
