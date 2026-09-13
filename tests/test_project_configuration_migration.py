from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_project_configuration_migration_preserves_legacy_data(unit, user_factory):
    owner = user_factory(unit=unit)
    previous = ("work", "0014_alter_backlogitem_options_and_more")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([previous])
    old = executor.loader.project_state([previous]).apps
    projects = []
    try:
        Project = old.get_model("work", "Project")
        Product = old.get_model("governance", "Product")
        product = Product.objects.create(
            name="Produto preservado",
            description="Produto",
            purpose="Entrega",
            expected_results="Resultado",
            owner_id=owner.pk,
            unit_id=unit.pk,
        )
        for approach in ("TRADITIONAL", "HYBRID", "SCRUM"):
            project = Project.objects.create(
                code=f"MIG-{approach}",
                title=approach,
                description="Anterior",
                unit_id=unit.pk,
                manager_id=owner.pk,
                created_by_id=owner.pk,
                product_manager_id=owner.pk,
                approach=approach,
                manager_role="SCRUM_MASTER" if approach == "SCRUM" else "PROJECT_MANAGER",
                scrum_enabled=approach == "SCRUM",
                planned_start=date(2026, 1, 1),
                planned_end=date(2026, 12, 31),
            )
            project.products.add(product)
            projects.append((project.pk, approach))
        old.get_model("work", "OKRCycle").objects.create(
            project_id=projects[1][0],
            title="Ciclo preservado",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            state="CLOSED",
            created_by_id=owner.pk,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        current = executor.loader.project_state(leaves).apps
        for pk, approach in projects:
            project = current.get_model("work", "Project").objects.get(pk=pk)
            assert project.approach == ("TRADITIONAL" if approach == "HYBRID" else approach)
            assert project.okr_enabled == (approach != "TRADITIONAL")
            assert project.scrum_enabled == (approach == "SCRUM")
            assert project.products.filter(pk=product.pk).exists()
            assert project.memberships.filter(user_id=owner.pk).exists()
            event = project.activities.get(event_type="CONFIGURATION_MIGRATED")
            assert event.metadata["product_manager"] == owner.pk
            assert event.metadata["approach"] == approach
        assert current.get_model("work", "OKRCycle").objects.filter(project_id=projects[1][0]).count() == 1
        assert current.get_model("governance", "Product").objects.get(pk=product.pk).owner_id == owner.pk
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        restored = executor.loader.project_state([previous]).apps
        for pk, approach in projects:
            project = restored.get_model("work", "Project").objects.get(pk=pk)
            assert project.approach == approach and project.product_manager_id == owner.pk
    finally:
        MigrationExecutor(connection).migrate(leaves)
