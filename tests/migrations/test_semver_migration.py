import pytest
from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_semver_migration_preserves_history_and_restores_guards(unit, user_factory):
    actor = user_factory(unit=unit)
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [
        ("governance", "0040_grcreport_semver_grcreport_version_series_and_more"),
        ("compliance", "0005_baselinerevision_semver_controltestrevision_semver_and_more"),
        ("core", "0026_notification_management_links"),
    ]
    executor.migrate(before)
    old = executor.loader.project_state(before).apps
    try:
        product = old.get_model("governance", "Product").objects.create(
            name="Historical", unit_id=unit.pk, owner_id=actor.pk
        )
        Version = old.get_model("governance", "ItemVersion")
        reserved = Version.objects.create(
            product_id=product.pk,
            unit_id=unit.pk,
            label="0.0.1",
            state="READY",
            content={"unchanged": True},
            sha256="a" * 64,
        )
        legacy = Version.objects.create(
            product_id=product.pk,
            unit_id=unit.pk,
            label="legado",
            state="LEGACY",
            content={"unchanged": True},
            sha256="b" * 64,
        )
        document = old.get_model("governance", "GuidingDocument").objects.create(
            code="MIG-SEMVER", kind="POLICY", owner_id=actor.pk, unit_id=unit.pk
        )
        revision = old.get_model("governance", "GuidingDocumentRevision").objects.create(
            document_id=document.pk, revision=2, title="Historic policy", created_by_id=actor.pk
        )
        linked = Version.objects.create(
            guiding_document_id=document.pk,
            guiding_revision_id=revision.pk,
            unit_id=unit.pk,
            label="edition two",
            state="READY",
            content={"title": "Historic policy", "summary": ""},
        )
        from core.semver_migration import mapping

        first = mapping(connection)
        assert mapping(connection) == first
        from io import StringIO
        from django.core.management import call_command

        output = StringIO()
        call_command("check_semver_migration", stdout=output, stderr=StringIO())
        assert '"original": "legado"' in output.getvalue()
        assert '"proposed": "0.0.2"' in output.getvalue()
        assert Version.objects.get(pk=legacy.pk).label == "legado"
        MigrationExecutor(connection).migrate(leaves)
        from governance.release_models import ItemVersion

        reserved.refresh_from_db()
        migrated = ItemVersion.objects.get(pk=legacy.pk)
        assert reserved.label == "0.0.1"
        assert migrated.label == "0.0.2"
        assert migrated.legacy_label == "legado"
        assert migrated.sha256 == legacy.sha256
        assert migrated.content == legacy.content
        assert migrated.created_at == legacy.created_at
        from governance.models import GuidingDocumentRevision

        document_version = ItemVersion.objects.get(pk=linked.pk)
        assert document_version.label == GuidingDocumentRevision.objects.get(pk=revision.pk).semver
        assert document_version.legacy_label == "edition two"
        with pytest.raises(IntegrityError), transaction.atomic():
            ItemVersion.objects.filter(pk=legacy.pk).update(label="2.0.0")
    finally:
        MigrationExecutor(connection).migrate(leaves)
