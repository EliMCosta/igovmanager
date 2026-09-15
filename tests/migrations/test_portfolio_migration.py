from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.models import AuditEvent

PREVIOUS = ("governance", "0005_application_configurationitem_product_and_more")
CURRENT = ("governance", "0008_portfolio_identifier_protection")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("conflict", [False, True])
def test_portfolio_migration_preserves_all_consumers_and_history(unit, user_factory, conflict):
    actor = user_factory()
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before_targets = [
        PREVIOUS,
        ("work", "0008_project_products"),
        ("core", "0010_portfolio_permissions"),
        ("compliance", "0003_programcontrol_applications_and_more"),
    ]
    executor.migrate(before_targets)
    old = executor.loader.project_state(before_targets).apps

    def get(name):
        return old.get_model("governance", name)

    today = timezone.localdate()
    sources = []
    consumers = []
    node_ids = []
    indicator_ids = []
    plan_ids = []
    bad_node = None
    try:
        for kind in ("APPLICATION", "COMPONENT"):
            source = get("Service").objects.create(
                name=kind,
                slug=kind.lower(),
                service_type=kind,
                description="Descrição original",
                unit_id=unit.pk,
                owner_id=actor.pk,
                audience="Servidores",
                request_instructions="Solicitação original",
                request_url="https://example.org/request",
                service_hours="24x7",
                availability_target="99.90",
                rto_hours=4,
                rpo_hours=1,
                support_contact="Suporte original",
            )
            node = get("TopologyNode").objects.create(
                kind="APPLICATION" if kind == "APPLICATION" else "CI",
                service=source,
                label=source.name,
                unit_id=unit.pk,
            )
            get("TopologyReachability").objects.create(ancestor=node, descendant=node, depth=0)
            source.refresh_from_db()
            sources.append(source)
            node_ids.append(node.pk)
        edge = get("TopologyEdge").objects.create(
            source_id=node_ids[0], target_id=node_ids[1], relation="HOSTED_ON"
        )
        get("TopologyReachability").objects.create(
            ancestor_id=node_ids[0], descendant_id=node_ids[1], depth=1
        )
        get("PlanningTemplate").objects.get_or_create(
            code="SISP", defaults={"name": "SISP", "is_default": True}
        )
        get("ReferenceValue").objects.get_or_create(
            kind="CONTINUITY_STRATEGY", code="RESTORE", defaults={"label": "Restauração"}
        )
        get("ReferenceValue").objects.get_or_create(
            kind="INDICATOR_UNIT", code="COUNT", defaults={"label": "Quantidade"}
        )
        # Build the fixture with the historical registry; live model signals
        # require fields introduced after the schema being tested here.
        body = get("GovernanceBody").objects.create(code="MIG", name="Migration", chair_id=actor.pk)
        cycle = get("PlanningCycle").objects.create(
            code="MIG",
            title="Migration",
            mode="CONSOLIDATED",
            scope="SELECTED_UNITS",
            template=get("PlanningTemplate").objects.get(code="SISP"),
            owner_id=actor.pk,
            preparation_body=body,
            inventory_body=body,
            final_body=body,
            created_by_id=actor.pk,
        )
        cycle.covered_units.add(unit.pk)
        plan = get("ICTPlan").objects.create(cycle=cycle, kind="CONSOLIDATED", code="MIG", title="Migration")
        foundation = get("PlanningFoundationRevision").objects.create(
            cycle=cycle,
            revision=1,
            created_by_id=actor.pk,
            work_start=today,
            work_end=today + timedelta(days=30),
        )
        revision = get("ICTPlanRevision").objects.create(
            plan=plan,
            foundation=foundation,
            revision=1,
            state="APPROVED",
            created_by_id=actor.pk,
            start_date=today,
            end_date=today + timedelta(days=365),
            next_review=today + timedelta(days=180),
            approved_by_id=actor.pk,
            approved_at=timezone.now(),
        )
        get("ICTPlan").objects.filter(pk=plan.pk).update(current_revision=revision)
        objective = get("ICTStrategicObjective").objects.create(code="MIG", unit_id=unit.pk)
        version = get("ICTStrategicObjectiveVersion").objects.create(
            objective=objective,
            plan_revision=revision,
            title="Migration",
            owner_id=actor.pk,
            start_date=today,
            target_date=today + timedelta(days=180),
        )
        campaign = get("PlanningNeedCampaign").objects.create(
            foundation_id=revision.foundation_id,
            title="Necessidades",
            starts_on=today,
            ends_on=today + timedelta(days=30),
            created_by_id=actor.pk,
        )
        need = get("PlanningNeed").objects.create(
            campaign=campaign, code="MIG", unit_id=unit.pk, requester_id=actor.pk, title="Migrar referências"
        )
        goal = get("PlanningGoal").objects.create(
            plan_revision=revision,
            strategic_objective_id=version.pk,
            code="MIG",
            title="Meta",
            target_date=today + timedelta(days=30),
            owner_id=actor.pk,
        )
        action = get("PlanningAction").objects.create(
            plan_revision=revision,
            goal=goal,
            code="MIG",
            title="Ação",
            owner_id=actor.pk,
            planned_start=today,
            planned_end=today + timedelta(days=20),
        )
        category = get("ReferenceValue").objects.create(kind="RISK_CATEGORY", code="MIG", label="Risco")
        risk = get("GovernanceRisk").objects.create(
            code="MIG",
            title="Risco",
            category=category,
            unit_id=unit.pk,
            owner_id=actor.pk,
            probability=2,
            impact=3,
            residual_probability=1,
            residual_impact=2,
            next_review=today + timedelta(days=30),
        )

        def comp(name):
            return old.get_model("compliance", name)

        release = comp("SCFCatalogRelease").objects.create(
            version="MIG", source_hash="a" * 64, source_name="Origem", imported_by_id=actor.pk
        )
        domain = comp("SCFDomain").objects.create(release=release, code="MIG", name="Domínio")
        control = comp("SCFControl").objects.create(
            release=release, domain=domain, code="MIG", title="Controle", weight=1, content_hash="b" * 64
        )
        program = comp("ComplianceProgram").objects.create(code="MIG", name="Programa", unit_id=unit.pk)
        baseline = comp("BaselineRevision").objects.create(
            program=program, release=release, revision=1, created_by_id=actor.pk
        )
        program_control = comp("ProgramControl").objects.create(baseline=baseline, control=control)
        consumers = [need, action, version, risk, program_control]
        for consumer in consumers:
            consumer.services.add(*sources)
        strategy = get("ReferenceValue").objects.get(kind="CONTINUITY_STRATEGY", code="RESTORE")
        measure = get("ReferenceValue").objects.get(kind="INDICATOR_UNIT", code="COUNT")
        for index, source in enumerate(sources):
            indicator = get("PerformanceIndicator").objects.create(
                code=f"MIG{index}",
                name="Indicador",
                unit_id=unit.pk,
                owner_id=actor.pk,
                service=source,
                unit_of_measure=measure,
                target_value=10,
                definition_hash="c" * 64,
            )
            indicator_ids.append(indicator.pk)
            plan = get("ContinuityPlan").objects.create(
                code=f"MIG{index}",
                title="Continuidade",
                unit_id=unit.pk,
                owner_id=actor.pk,
                service=source,
                strategy=strategy,
                next_review=today + timedelta(days=30),
            )
            plan_ids.append(plan.pk)
        publication = get("Publication").objects.create(
            resource_type="SERVICE",
            resource_id=sources[0].pk,
            slug="migrado",
            title="Título original",
            created_by_id=actor.pk,
            updated_by_id=actor.pk,
        )
        snapshot = get("PublishedSnapshot").objects.create(
            publication=publication,
            revision=1,
            slug="migrado",
            title="Título original",
            payload={"service_type": "Aplicação", "name": "Título original"},
            search_text="original",
            checksum="d" * 64,
            approved_by_id=actor.pk,
        )
        event = AuditEvent.append(
            action="CREATED",
            object_type="governance.service",
            object_id=str(sources[0].pk),
            after={"service_type": "APPLICATION"},
        )
        original_hash = event.entry_hash
        old_closure = list(
            get("TopologyReachability")
            .objects.order_by("ancestor_id", "descendant_id")
            .values_list("ancestor_id", "descendant_id", "depth")
        )
        if conflict:
            bad_node = get("TopologyNode").objects.get(pk=node_ids[0])
            get("TopologyNode").objects.filter(pk=bad_node.pk).update(kind="CI")
            with pytest.raises(RuntimeError, match="bloqueada"):
                MigrationExecutor(connection).migrate([CURRENT])
            assert get("Service").objects.filter(pk__in=[source.pk for source in sources]).count() == 2
            assert not get("Application").objects.exists()
            get("TopologyNode").objects.filter(pk=bad_node.pk).update(kind="APPLICATION")
        MigrationExecutor(connection).migrate([CURRENT])
        new = MigrationExecutor(connection).loader.project_state([CURRENT]).apps
        for index, (source, model_name, field, plural) in enumerate(
            zip(
                sources,
                ["Application", "ConfigurationItem"],
                ["application", "configuration_item"],
                ["applications", "configuration_items"],
                strict=True,
            )
        ):
            target = new.get_model("governance", model_name).objects.get(pk=source.pk)
            for field_info in target._meta.concrete_fields:
                assert getattr(target, field_info.attname) == getattr(source, field_info.attname)
            node = new.get_model("governance", "TopologyNode").objects.get(pk=node_ids[index])
            assert node.service_id is None and getattr(node, field + "_id") == target.pk
            for old_consumer in consumers:
                consumer = new.get_model(
                    old_consumer._meta.app_label, old_consumer._meta.model_name
                ).objects.get(pk=old_consumer.pk)
                assert not consumer.services.exists()
                assert list(getattr(consumer, plural).values_list("pk", flat=True)) == [target.pk]
            for name, identifier in [
                ("PerformanceIndicator", indicator_ids[index]),
                ("ContinuityPlan", plan_ids[index]),
            ]:
                consumer = new.get_model("governance", name).objects.get(pk=identifier)
                assert consumer.service_id is None and getattr(consumer, field + "_id") == target.pk
        assert new.get_model("governance", "TopologyEdge").objects.get(pk=edge.pk).target_id == node_ids[1]
        assert (
            list(
                new.get_model("governance", "TopologyReachability")
                .objects.order_by("ancestor_id", "descendant_id")
                .values_list("ancestor_id", "descendant_id", "depth")
            )
            == old_closure
        )
        preserved = new.get_model("governance", "PublishedSnapshot").objects.get(pk=snapshot.pk)
        assert preserved.payload == snapshot.payload and preserved.checksum == snapshot.checksum
        event.refresh_from_db()
        assert event.entry_hash == original_hash
        assert new.get_model("governance", "Product").objects.count() == 0
        # A subsequent M:N insertion must not collide with copied sequence values on PostgreSQL.
        extra = new.get_model("governance", "Application").objects.create(
            name="Nova aplicação", slug="extra", unit_id=unit.pk
        )
        new.get_model("governance", "PlanningNeed").objects.get(pk=need.pk).applications.add(extra)
    finally:
        if bad_node is not None:
            get("TopologyNode").objects.filter(pk=bad_node.pk).update(kind="APPLICATION")
        MigrationExecutor(connection).migrate(leaves)
