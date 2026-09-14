from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_existing_contributions_become_explicit_release_links(unit, user_factory):
    actor = user_factory(unit=unit)
    previous = ("work", "0017_finish_project_configuration")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([previous])
    old = executor.loader.project_state([previous]).apps
    try:
        product = old.get_model("governance", "Product").objects.create(
            name="Legacy product",
            description="Preserve",
            purpose="Purpose",
            expected_results="Results",
            owner_id=actor.pk,
            unit_id=unit.pk,
        )
        project = old.get_model("work", "Project").objects.create(
            code="MIG-CATALOG",
            title="Existing",
            description="Existing",
            manager_id=actor.pk,
            created_by_id=actor.pk,
            unit_id=unit.pk,
            planned_start=date(2026, 1, 1),
            planned_end=date(2026, 12, 31),
        )
        version = old.get_model("governance", "ItemVersion").objects.create(
            product_id=product.pk,
            label="1.0",
            unit_id=unit.pk,
        )
        contribution = old.get_model("work", "VersionProject").objects.create(
            project_id=project.pk,
            version_id=version.pk,
        )
        release = old.get_model("governance", "Release").objects.create(
            code="MIG-REL",
            title="Existing",
            unit_id=unit.pk,
            owner_id=actor.pk,
        )
        item = old.get_model("governance", "ReleaseItem").objects.create(
            release_id=release.pk,
            version_id=version.pk,
        )
        task = old.get_model("work", "Task").objects.create(
            project_id=project.pk,
            title="Accepted milestone",
            structure_type="MILESTONE",
            created_by_id=actor.pk,
            assignee_id=actor.pk,
            unit_id=unit.pk,
        )
        from django.utils import timezone

        delivery = old.get_model("work", "ReleaseDelivery").objects.create(
            contribution_id=contribution.pk,
            task_id=task.pk,
            accepted_by_id=actor.pk,
            accepted_at=timezone.now(),
            accepted_task_snapshot={"title": "Preserved"},
        )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        current = executor.loader.project_state(leaves).apps
        assert (
            current.get_model("work", "ProjectReleaseLink")
            .objects.filter(
                contribution_id=contribution.pk,
                item_id=item.pk,
            )
            .count()
            == 1
        )
        assert (
            current.get_model("work", "Project")
            .objects.get(pk=project.pk)
            .products.filter(pk=product.pk)
            .exists()
        )
        preserved = current.get_model("work", "ReleaseDelivery").objects.get(pk=delivery.pk)
        assert preserved.contribution_id == contribution.pk
        assert preserved.accepted_at == delivery.accepted_at
        assert preserved.accepted_task_snapshot == {"title": "Preserved"}
    finally:
        MigrationExecutor(connection).migrate(leaves)
