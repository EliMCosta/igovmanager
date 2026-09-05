from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import FieldDoesNotExist
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

CURRENT_SCHEMA_TARGET = [
    ("core", "0013_alter_capability_code"),
    ("governance", "0028_ictplanrevision_no_budget_reason_and_more"),
    ("compliance", "0010_program_campaign_closure"),
    ("integrations", "0004_unique_external_local_owner"),
    ("work", "0003_planningactionprojectlink"),
]


@pytest.fixture(autouse=True)
def restore_current_schema_after_migration_test(transactional_db):
    yield
    MigrationExecutor(connection).migrate(CURRENT_SCHEMA_TARGET)


@pytest.mark.django_db(transaction=True)
def test_objective_consolidation_migration_preserves_relations_and_groups_versions():
    old_target = [("governance", "0017_planning_item_visibility")]
    new_target = [("governance", "0018_consolidate_strategic_objectives")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    old_apps = executor.loader.project_state(old_target).apps

    try:
        User = old_apps.get_model("auth", "User")
        Unit = old_apps.get_model("core", "OrganizationUnit")
        ReferenceValue = old_apps.get_model("governance", "ReferenceValue")
        Body = old_apps.get_model("governance", "GovernanceBody")
        Objective = old_apps.get_model("governance", "GovernanceObjective")
        Decision = old_apps.get_model("governance", "GovernanceDecision")
        PerformanceIndicator = old_apps.get_model("governance", "PerformanceIndicator")
        Service = old_apps.get_model("governance", "Service")
        Process = old_apps.get_model("governance", "ITProcess")
        Template = old_apps.get_model("governance", "PlanningTemplate")
        Cycle = old_apps.get_model("governance", "PlanningCycle")
        Foundation = old_apps.get_model("governance", "PlanningFoundationRevision")
        Plan = old_apps.get_model("governance", "ICTPlan")
        Revision = old_apps.get_model("governance", "ICTPlanRevision")
        OldVersion = old_apps.get_model("governance", "PlanningStrategicObjective")
        PlanningIndicator = old_apps.get_model("governance", "PlanningIndicator")
        Goal = old_apps.get_model("governance", "PlanningGoal")

        owner = User.objects.create(username="objective-migration-owner")
        unit = Unit.objects.create(code="MIG-OBJ", name="Unidade de migração")
        process_category = ReferenceValue.objects.create(
            kind="PROCESS_CATEGORY",
            code="MIGRATION",
            label="Migração",
            description="",
        )
        indicator_unit = ReferenceValue.objects.create(
            kind="INDICATOR_UNIT",
            code="PERCENT-MIGRATION",
            label="Percentual",
            description="",
        )
        service = Service.objects.create(
            name="Serviço relacionado",
            slug="servico-relacionado-migracao",
            service_type="BUSINESS",
            description="Serviço preservado.",
            audience="Interna",
            request_instructions="",
            request_url="",
            service_hours="",
            support_contact="",
            unit=unit,
        )
        process = Process.objects.create(
            code="PROC-MIG",
            name="Processo relacionado",
            slug="processo-relacionado-migracao",
            description="Processo preservado.",
            purpose="Validar a migração.",
            inputs="",
            outputs="",
            document_url="",
            next_review=date(2027, 1, 1),
            category=process_category,
            owner=owner,
            unit=unit,
        )
        legacy = Objective.objects.create(
            code="LEG-MIG-01",
            title="Objetivo legado",
            description="Descrição legada preservada.",
            unit=unit,
            owner=owner,
            start_date=date(2025, 1, 1),
            target_date=date(2027, 12, 31),
            status="AT_RISK",
            target_description="Resultado legado preservado.",
            progress_percent=64,
        )
        legacy.services.add(service)
        legacy.processes.add(process)
        body = Body.objects.create(
            code="BODY-MIG",
            name="Comitê de migração",
            mandate="Deliberar.",
            chair=owner,
        )
        decision = Decision.objects.create(
            reference="DEC-MIG-OBJ",
            title="Decisão vinculada",
            unit=unit,
            decision_body=body,
            decided_on=date(2026, 1, 1),
            decision="Preservar o objetivo.",
            rationale="Histórico.",
            owner=owner,
            objective=legacy,
            evidence_url="",
        )
        operational_indicator = PerformanceIndicator.objects.create(
            code="IND-OPER-MIG",
            name="Indicador operacional",
            description="Indicador ligado à identidade.",
            direction="AT_LEAST",
            target_value=Decimal("90.00"),
            periodicity="MONTHLY",
            calculation_method="Cálculo.",
            deduction_rule="",
            owner=owner,
            unit=unit,
            unit_of_measure=indicator_unit,
            objective=legacy,
        )

        template = Template.objects.create(
            code="TPL-MIG-OBJ",
            name="Template de migração",
            description="",
        )
        cycle = Cycle.objects.create(
            code="CYCLE-MIG-OBJ",
            title="Ciclo selecionado",
            slug="cycle-mig-obj",
            mode="SEPARATE",
            scope="SELECTED_UNITS",
            template=template,
            owner=owner,
            preparation_body=body,
            inventory_body=body,
            final_body=body,
            created_by=owner,
        )
        cycle.covered_units.add(unit)
        foundation = Foundation.objects.create(
            cycle=cycle,
            revision=1,
            state="READY",
            methodology="Método.",
            organizational_strategies="Estratégia.",
            work_plan="Plano de trabalho.",
            work_start=date(2025, 1, 1),
            work_end=date(2025, 6, 30),
            previous_plan_results="Resultados.",
            ict_organization="Organização.",
            execution_capacity="Capacidade.",
            preparation_hash="a" * 64,
            diagnosis_hash="b" * 64,
            created_by=owner,
        )
        plan = Plan.objects.create(
            cycle=cycle,
            kind="PETI",
            code="PETI-MIG",
            title="PETI de migração",
            slug="peti-mig",
        )

        def revision(number, state, predecessor=None):
            return Revision.objects.create(
                plan=plan,
                foundation=foundation,
                revision=number,
                predecessor=predecessor,
                start_date=date(2026, 1, 1),
                end_date=date(2029, 12, 31),
                next_review=date(2026 + number, 1, 1),
                state=state,
                presentation="Apresentação.",
                introduction="Introdução.",
                terms_and_abbreviations="",
                content_hash=f"{number}" * 64,
                snapshot_sha256=f"{number}" * 64,
                created_by=owner,
            )

        first_revision = revision(1, "SUPERSEDED")
        second_revision = revision(2, "APPROVED", first_revision)
        first_version = OldVersion.objects.create(
            plan_revision=first_revision,
            code="OBJ-PLAN-MIG",
            title="Definição inicial",
            description="Descrição inicial.",
            owner=owner,
            visibility="PUBLIC",
        )
        second_version = OldVersion.objects.create(
            plan_revision=second_revision,
            code="obj-plan-mig",
            title="Definição revisada",
            description="Descrição revisada.",
            owner=owner,
            visibility="INTERNAL",
        )
        planning_indicator = PlanningIndicator.objects.create(
            plan_revision=first_revision,
            objective=first_version,
            code="IND-PLAN-MIG",
            name="Indicador do plano",
            description="Preservar a versão.",
            calculation_method="Cálculo.",
            unit_of_measure="%",
            direction="HIGHER",
            target_value=Decimal("95.0000"),
            target_date=date(2027, 12, 31),
            owner=owner,
        )
        goal = Goal.objects.create(
            plan_revision=first_revision,
            strategic_objective=first_version,
            code="GOAL-MIG",
            title="Meta preservada",
            description="Meta.",
            target_description="Resultado.",
            target_date=date(2027, 12, 31),
            owner=owner,
        )

        ids = {
            "legacy": legacy.pk,
            "decision": decision.pk,
            "operational_indicator": operational_indicator.pk,
            "service": service.pk,
            "process": process.pk,
            "first_version": first_version.pk,
            "second_version": second_version.pk,
            "planning_indicator": planning_indicator.pk,
            "goal": goal.pk,
            "unit": unit.pk,
        }
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(new_target)

    new_apps = executor.loader.project_state(new_target).apps
    NewObjective = new_apps.get_model("governance", "GovernanceObjective")
    Definition = new_apps.get_model("governance", "StrategicObjectiveVersion")
    NewDecision = new_apps.get_model("governance", "GovernanceDecision")
    NewPerformanceIndicator = new_apps.get_model("governance", "PerformanceIndicator")
    NewPlanningIndicator = new_apps.get_model("governance", "PlanningIndicator")
    NewGoal = new_apps.get_model("governance", "PlanningGoal")

    migrated_legacy = NewObjective.objects.get(pk=ids["legacy"])
    legacy_definition = Definition.objects.get(
        objective=migrated_legacy,
        origin="LEGACY",
    )
    assert migrated_legacy.status == "AT_RISK"
    assert migrated_legacy.progress_percent == 64
    assert legacy_definition.title == "Objetivo legado"
    assert legacy_definition.description == "Descrição legada preservada."
    assert legacy_definition.target_description == "Resultado legado preservado."
    assert set(legacy_definition.services.values_list("pk", flat=True)) == {ids["service"]}
    assert set(legacy_definition.processes.values_list("pk", flat=True)) == {ids["process"]}
    assert NewDecision.objects.get(pk=ids["decision"]).objective_id == ids["legacy"]
    assert NewPerformanceIndicator.objects.get(pk=ids["operational_indicator"]).objective_id == ids["legacy"]

    first = Definition.objects.get(pk=ids["first_version"])
    second = Definition.objects.get(pk=ids["second_version"])
    assert first.objective_id == second.objective_id
    planned_identity = NewObjective.objects.get(pk=first.objective_id)
    assert planned_identity.code == "OBJ-PLAN-MIG"
    assert planned_identity.unit_id == ids["unit"]
    assert first.start_date == date(2026, 1, 1)
    assert first.target_date == date(2029, 12, 31)
    assert first.target_description == "Descrição inicial."
    assert NewPlanningIndicator.objects.get(pk=ids["planning_indicator"]).objective_id == ids["first_version"]
    assert NewGoal.objects.get(pk=ids["goal"]).strategic_objective_id == ids["first_version"]
    MigrationExecutor(connection).migrate(
        [("governance", "0021_guiding_documents_cascade_schema")]
    )
    # O indicador deixa de apontar para o objetivo legado para que a subida de
    # volta ao schema atual (0027 exclui objetivos fora de plano e bloqueia
    # indicadores escopados a eles) não encontre dados órfãos no teardown.
    cleanup_apps = MigrationExecutor(connection).loader.project_state(
        [("governance", "0021_guiding_documents_cascade_schema")]
    ).apps
    cleanup_apps.get_model("governance", "PerformanceIndicator").objects.filter(
        pk=ids["operational_indicator"]
    ).update(objective=None, service_id=ids["service"])


@pytest.mark.django_db(transaction=True)
def test_unified_indicator_migration_preserves_snapshots_and_converts_measurements():
    old_target = [("governance", "0022_published_snapshot_metadata")]
    new_target = [("governance", "0023_unified_indicator_portfolio")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    old_apps = executor.loader.project_state(old_target).apps

    User = old_apps.get_model("auth", "User")
    Unit = old_apps.get_model("core", "OrganizationUnit")
    ReferenceValue = old_apps.get_model("governance", "ReferenceValue")
    Body = old_apps.get_model("governance", "GovernanceBody")
    Service = old_apps.get_model("governance", "Service")
    Objective = old_apps.get_model("governance", "ICTStrategicObjective")
    ObjectiveVersion = old_apps.get_model(
        "governance", "ICTStrategicObjectiveVersion"
    )
    PerformanceIndicator = old_apps.get_model("governance", "PerformanceIndicator")
    Template = old_apps.get_model("governance", "PlanningTemplate")
    Cycle = old_apps.get_model("governance", "PlanningCycle")
    Foundation = old_apps.get_model("governance", "PlanningFoundationRevision")
    Plan = old_apps.get_model("governance", "ICTPlan")
    Revision = old_apps.get_model("governance", "ICTPlanRevision")
    PlanningIndicator = old_apps.get_model("governance", "PlanningIndicator")
    MonitoringPeriod = old_apps.get_model("governance", "PlanningMonitoringPeriod")
    PlanningIndicatorUpdate = old_apps.get_model(
        "governance", "PlanningIndicatorUpdate"
    )
    PlanningDecision = old_apps.get_model("governance", "PlanningDecision")

    owner = User.objects.create(username="indicator-migration-owner", is_active=True)
    reviewer = User.objects.create(username="indicator-migration-reviewer", is_active=True)
    unit = Unit.objects.create(code="IND-MIG", name="Unidade da migração")
    measure_unit = ReferenceValue.objects.create(
        kind="INDICATOR_UNIT",
        code="MIG-PERCENT",
        label="%",
        description="",
    )
    body = Body.objects.create(
        code="IND-MIG-BODY",
        name="Comitê da migração",
        mandate="Deliberar.",
        chair=reviewer,
    )
    service = Service.objects.create(
        name="Serviço da migração",
        slug="servico-indicador-migracao",
        service_type="BUSINESS",
        description="Serviço usado na classificação.",
        audience="Interna",
        request_instructions="",
        request_url="",
        service_hours="",
        support_contact="",
        unit=unit,
    )
    objective = Objective.objects.create(code="OETIC-MIG", unit=unit)
    template = Template.objects.create(
        code="IND-MIG-TPL",
        name="Template da migração",
        description="",
    )
    cycle = Cycle.objects.create(
        code="IND-MIG-CYCLE",
        title="Ciclo da migração",
        slug="indicador-migracao",
        mode="SEPARATE",
        scope="SELECTED_UNITS",
        template=template,
        owner=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        monitoring_cadence="MONTHLY",
        created_by=owner,
    )
    cycle.covered_units.add(unit)
    foundation = Foundation.objects.create(
        cycle=cycle,
        revision=1,
        state="READY",
        methodology="Método.",
        organizational_strategies="Estratégia.",
        work_plan="Plano.",
        work_start=date(2026, 1, 1),
        work_end=date(2026, 6, 30),
        previous_plan_results="Resultados.",
        ict_organization="Organização.",
        execution_capacity="Capacidade.",
        preparation_hash="a" * 64,
        diagnosis_hash="b" * 64,
        created_by=owner,
    )
    plan = Plan.objects.create(
        cycle=cycle,
        kind="PETI",
        code="PETI-IND-MIG",
        title="PETI da migração",
        slug="peti-indicador-migracao",
    )
    frozen_snapshot = {
        "public": {"indicators": [{"code": "LEGACY", "target": "95.0000"}]},
        "restricted": {"marker": "não alterar"},
    }
    frozen_bytes = json.dumps(
        frozen_snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    revision = Revision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        next_review=date(2026, 6, 30),
        state="APPROVED",
        presentation="Apresentação.",
        introduction="Introdução.",
        terms_and_abbreviations="",
        snapshot=frozen_snapshot,
        snapshot_sha256="c" * 64,
        created_by=owner,
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    objective_version = ObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=revision,
        origin="PLANNING",
        visibility="PUBLIC",
        sort_order=100,
        title="Objetivo da migração",
        description="Descrição.",
        target_description="Resultado.",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=owner,
    )
    linked_canonical = PerformanceIndicator.objects.create(
        code="LINKED-MIG",
        name="Indicador central vinculado",
        description="Classificação pelo serviço.",
        unit=unit,
        owner=owner,
        objective=objective,
        unit_of_measure=measure_unit,
        direction="AT_LEAST",
        target_value=Decimal("90"),
        periodicity="MONTHLY",
        calculation_method="Cálculo central.",
    )
    service_canonical = PerformanceIndicator.objects.create(
        code="SERVICE-MIG",
        name="Indicador central de serviço",
        description="Classificação operacional de produto.",
        unit=unit,
        owner=owner,
        service=service,
        unit_of_measure=measure_unit,
        direction="AT_LEAST",
        target_value=Decimal("90"),
        periodicity="MONTHLY",
        calculation_method="Cálculo do serviço.",
    )
    linked_commitment = PlanningIndicator.objects.create(
        plan_revision=revision,
        objective=objective_version,
        linked_indicator=linked_canonical,
        code="PLAN-LINKED-MIG",
        name="Definição aceita no plano",
        description="Snapshot aceito.",
        calculation_method="Cálculo aceito.",
        unit_of_measure="%",
        direction="HIGHER",
        target_value=Decimal("92"),
        target_date=date(2026, 12, 31),
        owner=owner,
        visibility="PUBLIC",
    )
    unlinked_commitment = PlanningIndicator.objects.create(
        plan_revision=revision,
        objective=objective_version,
        code="PLAN-NEW-MIG",
        name="Indicador novo do plano",
        description="Criar canônico.",
        calculation_method="Cálculo novo.",
        unit_of_measure="%",
        direction="EXACT",
        target_value=Decimal("100"),
        target_date=date(2026, 12, 31),
        owner=owner,
        visibility="PUBLIC",
    )
    second_revision = Revision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=2,
        predecessor=revision,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        next_review=date(2026, 9, 30),
        state="DRAFT",
        presentation="Apresentação revisada.",
        introduction="Introdução revisada.",
        terms_and_abbreviations="",
        created_by=owner,
    )
    second_objective_version = ObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=second_revision,
        origin="PLANNING",
        visibility="PUBLIC",
        sort_order=100,
        title="Objetivo revisado da migração",
        description="Descrição revisada.",
        target_description="Resultado revisado.",
        start_date=second_revision.start_date,
        target_date=second_revision.end_date,
        owner=owner,
    )
    repeated_commitment = PlanningIndicator.objects.create(
        plan_revision=second_revision,
        objective=second_objective_version,
        code="PLAN-NEW-MIG",
        name="Indicador revisado do plano",
        description="Reutilizar o canônico da revisão mais recente.",
        calculation_method="Cálculo revisado.",
        unit_of_measure="%",
        direction="LOWER",
        target_value=Decimal("98"),
        target_date=date(2026, 12, 31),
        owner=owner,
        visibility="PUBLIC",
    )
    pdti_plan = Plan.objects.create(
        cycle=cycle,
        kind="PDTI",
        code="PDTI-IND-MIG",
        title="PDTI da migração",
        slug="pdti-indicador-migracao",
    )
    pdti_revision = Revision.objects.create(
        plan=pdti_plan,
        foundation=foundation,
        revision=1,
        strategic_plan_revision=revision,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        next_review=date(2026, 6, 30),
        state="DRAFT",
        presentation="Apresentação tática.",
        introduction="Introdução tática.",
        terms_and_abbreviations="",
        created_by=owner,
    )
    pdti_local_objective = ObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=pdti_revision,
        origin="PLANNING",
        visibility="PUBLIC",
        sort_order=100,
        title="Cópia local legada do objetivo",
        description="Definição local que deve apontar de volta ao PETI.",
        target_description="Resultado tático.",
        start_date=pdti_revision.start_date,
        target_date=pdti_revision.end_date,
        owner=owner,
    )
    pdti_commitment = PlanningIndicator.objects.create(
        plan_revision=pdti_revision,
        objective=pdti_local_objective,
        code="PDTI-NEW-MIG",
        name="Indicador tático migrado",
        description="Compromisso próprio do PDTI.",
        calculation_method="Cálculo tático.",
        unit_of_measure="%",
        direction="HIGHER",
        target_value=Decimal("80"),
        target_date=date(2026, 12, 31),
        owner=owner,
        visibility="PUBLIC",
    )
    period = MonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        due_date=date(2026, 2, 15),
        state="APPROVED",
        submitted_by=owner,
        submitted_at=timezone.now(),
        decision_recorder=reviewer,
    )
    old_update = PlanningIndicatorUpdate.objects.create(
        period=period,
        indicator=unlinked_commitment,
        actual_value=Decimal("100"),
        narrative="Resultado preservado.",
        evidence_url="https://example.invalid/evidencia-migrada",
        updated_by=owner,
    )
    returned_period = MonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        due_date=date(2026, 3, 15),
        state="RETURNED",
        submitted_by=owner,
        submitted_at=timezone.now(),
        decision_recorder=reviewer,
    )
    PlanningDecision.objects.create(
        gate="MONITORING_REPORT",
        monitoring_period=returned_period,
        body=body,
        outcome="RETURNED",
        reference="ATA-IND-MIG-RETURN",
        decided_on=date(2026, 3, 10),
        opinion="Corrigir a memória de cálculo migrada.",
        evidence_url="https://example.invalid/ata-retorno-migrada",
        snapshot_hash="d" * 64,
        submitted_by=owner,
        recorded_by=reviewer,
    )
    returned_update = PlanningIndicatorUpdate.objects.create(
        period=returned_period,
        indicator=unlinked_commitment,
        actual_value=Decimal("97"),
        narrative="Resultado devolvido preservado.",
        evidence_url="",
        updated_by=owner,
    )
    open_period = MonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=date(2026, 3, 1),
        period_end=date(2026, 3, 31),
        due_date=date(2026, 4, 15),
        state="OPEN",
    )
    open_update = PlanningIndicatorUpdate.objects.create(
        period=open_period,
        indicator=unlinked_commitment,
        actual_value=Decimal("96"),
        narrative="Rascunho migrado.",
        evidence_url="",
        updated_by=owner,
    )
    ids = {
        "revision": revision.pk,
        "linked_canonical": linked_canonical.pk,
        "linked_commitment": linked_commitment.pk,
        "service_canonical": service_canonical.pk,
        "unlinked_commitment": unlinked_commitment.pk,
        "repeated_commitment": repeated_commitment.pk,
        "pdti_commitment": pdti_commitment.pk,
        "peti_objective_version": objective_version.pk,
        "period": period.pk,
        "update": old_update.pk,
        "returned_period": returned_period.pk,
        "returned_update": returned_update.pk,
        "open_period": open_period.pk,
        "open_update": open_update.pk,
        "unit": unit.pk,
    }

    executor = MigrationExecutor(connection)
    executor.migrate(new_target)
    apps = executor.loader.project_state(new_target).apps
    NewRevision = apps.get_model("governance", "ICTPlanRevision")
    NewIndicator = apps.get_model("governance", "PerformanceIndicator")
    Commitment = apps.get_model("governance", "PlanningIndicatorCommitment")
    Link = apps.get_model("governance", "PlanningIndicatorMeasurement")

    migrated_revision = NewRevision.objects.get(pk=ids["revision"])
    migrated_bytes = json.dumps(
        migrated_revision.snapshot,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    assert migrated_bytes == frozen_bytes
    linked = NewIndicator.objects.get(pk=ids["linked_canonical"])
    assert (linked.management_level, linked.nature) == ("STRATEGIC", "OUTCOME")
    service_indicator = NewIndicator.objects.get(pk=ids["service_canonical"])
    assert (service_indicator.management_level, service_indicator.nature) == (
        "OPERATIONAL",
        "OUTPUT",
    )
    linked_plan = Commitment.objects.get(pk=ids["linked_commitment"])
    assert linked_plan.indicator_id == linked.pk
    assert linked_plan.definition_snapshot["code"] == "PLAN-LINKED-MIG"
    assert linked_plan.definition_snapshot["name"] == "Definição aceita no plano"
    assert linked_plan.definition_hash != linked.definition_hash
    created_plan = Commitment.objects.get(pk=ids["unlinked_commitment"])
    created = created_plan.indicator
    assert (created.management_level, created.nature) == ("STRATEGIC", "OUTCOME")
    assert created.unit_id == ids["unit"]
    assert created.direction == "AT_MOST"
    assert created.unit_of_measure.label == "%"
    repeated_plan = Commitment.objects.get(pk=ids["repeated_commitment"])
    assert repeated_plan.indicator_id == created.pk
    assert created_plan.definition_snapshot["name"] == "Indicador novo do plano"
    assert created_plan.definition_snapshot["direction"]["code"] == "EXACT"
    assert repeated_plan.definition_snapshot["name"] == "Indicador revisado do plano"
    assert repeated_plan.definition_snapshot["direction"]["code"] == "AT_MOST"
    assert repeated_plan.definition_hash == created.definition_hash
    migrated_pdti = Commitment.objects.select_related("indicator").get(
        pk=ids["pdti_commitment"]
    )
    assert migrated_pdti.objective_id == ids["peti_objective_version"]
    assert migrated_pdti.indicator.management_level == "TACTICAL"
    measurement_link = Link.objects.select_related("measurement").get(pk=ids["update"])
    assert measurement_link.commitment_id == created_plan.pk
    assert measurement_link.measurement.actual_value == Decimal("100")
    assert measurement_link.measurement.state == "APPROVED"
    assert measurement_link.measurement.source_monitoring_period_id == ids["period"]
    assert (
        measurement_link.measurement.evidence_url
        == "https://example.invalid/evidencia-migrada"
    )
    returned_link = Link.objects.select_related("measurement").get(
        pk=ids["returned_update"]
    )
    assert returned_link.measurement.state == "RETURNED"
    assert returned_link.measurement.source_monitoring_period_id == ids[
        "returned_period"
    ]
    assert returned_link.measurement.submitted_by_id == owner.pk
    assert returned_link.measurement.reviewer_id == reviewer.pk
    assert returned_link.measurement.returned_by_id == reviewer.pk
    assert (
        returned_link.measurement.return_reason
        == "Corrigir a memória de cálculo migrada."
    )
    open_link = Link.objects.select_related("measurement").get(pk=ids["open_update"])
    assert open_link.measurement.state == "DRAFT"
    assert open_link.measurement.source_monitoring_period_id == ids["open_period"]
    assert open_link.measurement.submitted_by_id is None
    assert open_link.measurement.submitted_at is None
    assert open_link.measurement.reviewer_id is None


@pytest.mark.django_db(transaction=True)
def test_guiding_document_cascade_migration_preserves_history_and_assignments():
    old_targets = [
        ("core", "0008_alter_capability_code"),
        ("compliance", "0010_program_campaign_closure"),
        ("governance", "0019_alter_planningmonitoringperiod_state"),
    ]
    new_targets = [("governance", "0021_guiding_documents_cascade_schema")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_targets)
    old_apps = executor.loader.project_state(old_targets).apps

    User = old_apps.get_model("auth", "User")
    Unit = old_apps.get_model("core", "OrganizationUnit")
    Capability = old_apps.get_model("core", "Capability")
    AccessRole = old_apps.get_model("core", "AccessRole")
    RoleAssignment = old_apps.get_model("core", "RoleAssignment")
    AuditEvent = old_apps.get_model("core", "AuditEvent")
    Release = old_apps.get_model("compliance", "SCFCatalogRelease")
    Domain = old_apps.get_model("compliance", "SCFDomain")
    Control = old_apps.get_model("compliance", "SCFControl")
    Program = old_apps.get_model("compliance", "ComplianceProgram")
    Baseline = old_apps.get_model("compliance", "BaselineRevision")
    Requirement = old_apps.get_model("compliance", "BaselineRequirementSnapshot")
    Document = old_apps.get_model("governance", "NormativeInstrument")
    DocumentRevision = old_apps.get_model("governance", "NormativeRevision")
    Publication = old_apps.get_model("governance", "Publication")
    Snapshot = old_apps.get_model("governance", "PublishedSnapshot")
    Body = old_apps.get_model("governance", "GovernanceBody")
    Template = old_apps.get_model("governance", "PlanningTemplate")
    Cycle = old_apps.get_model("governance", "PlanningCycle")
    Foundation = old_apps.get_model("governance", "PlanningFoundationRevision")
    Campaign = old_apps.get_model("governance", "PlanningNeedCampaign")
    Need = old_apps.get_model("governance", "PlanningNeed")
    Plan = old_apps.get_model("governance", "ICTPlan")
    PlanRevision = old_apps.get_model("governance", "ICTPlanRevision")
    Objective = old_apps.get_model("governance", "GovernanceObjective")
    ObjectiveVersion = old_apps.get_model("governance", "StrategicObjectiveVersion")

    actor = User.objects.create(username="guiding-migration-actor", is_active=True)
    reviewer = User.objects.create(username="guiding-migration-reviewer", is_active=True)
    unit = Unit.objects.create(code="GUIDE-MIG", name="Unidade da migração direcionadora")
    manage, _ = Capability.objects.update_or_create(
        code="governance.normatives.manage",
        defaults={
            "name": "Gerenciar normativos",
            "description": "Capacidade legada.",
            "category": "GOVERNANCE",
        },
    )
    review, _ = Capability.objects.update_or_create(
        code="governance.normatives.review",
        defaults={
            "name": "Revisar normativos",
            "description": "Capacidade legada.",
            "category": "GOVERNANCE",
        },
    )
    access_role = AccessRole.objects.create(
        code="GUIDING_MIGRATION_ROLE",
        name="Papel legado de normativos",
    )
    access_role.capabilities.add(manage, review)
    RoleAssignment.objects.create(user=actor, role=access_role, unit=unit)

    release = Release.objects.create(
        version="guiding-migration",
        source_hash="a" * 64,
        source_name="scf.csv",
        imported_by=actor,
        summary={},
    )
    domain = Domain.objects.create(
        release=release,
        code="GOV",
        name="Governança",
    )
    control = Control.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Controle preservado",
        description="Controle relacionado ao documento.",
        cadence="ANNUAL",
        source_cadence="Annual",
        question="O controle está definido?",
        weight=5,
        maturity_criteria={},
        content_hash="b" * 64,
    )
    body = Body.objects.create(
        code="BODY-GUIDE-MIG",
        name="Comitê de migração",
        mandate="Deliberar documentos e planos.",
        chair=reviewer,
    )
    document = Document.objects.create(
        code="POL-GUIDE-MIG",
        kind="POLICY",
        unit=unit,
        owner=actor,
        slug="pol-guide-mig",
        visibility="PUBLISHABLE",
    )
    document_revision = DocumentRevision.objects.create(
        instrument=document,
        revision=1,
        state="APPROVED",
        title="Política preservada",
        summary="Conteúdo histórico preservado.",
        issuer="Autoridade pública",
        reference="POL-GUIDE-MIG-R1",
        jurisdiction="Brasil",
        approval_body=body,
        published_on=date(2026, 1, 1),
        effective_from=date(2026, 1, 1),
        effective_to=date(2029, 12, 31),
        next_review=date(2027, 1, 1),
        catalog_release=release,
        source_kind="FILE",
        file="governance/normatives/preserved/policy.pdf",
        original_name="policy.pdf",
        mime_type="application/pdf",
        size=321,
        source_sha256="c" * 64,
        content_hash="d" * 64,
        created_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
        reviewer=reviewer,
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    document_revision.controls.add(control)
    Document.objects.filter(pk=document.pk).update(current_revision=document_revision)
    publication = Publication.objects.create(
        resource_type="NORMATIVE",
        resource_id=document.pk,
        slug="pol-guide-mig",
        title="Política preservada",
        state="PUBLISHED",
        draft_payload={"revision_id": str(document_revision.pk)},
        created_by=actor,
        updated_by=actor,
    )
    published_snapshot = Snapshot.objects.create(
        id=uuid4(),
        publication=publication,
        revision=1,
        payload={"title": "Política preservada"},
        checksum="e" * 64,
        approved_by=reviewer,
    )
    program = Program.objects.create(
        code="PROGRAM-GUIDE-MIG",
        name="Programa preservado",
        description="Programa de conformidade.",
        unit=unit,
    )
    baseline = Baseline.objects.create(
        program=program,
        release=release,
        revision=1,
        notes="Baseline histórico.",
        created_by=actor,
    )
    requirement = Requirement.objects.create(
        baseline=baseline,
        source_revision=document_revision,
        source_type="NORMATIVE",
        classification="MCR",
        rationale="Obrigação preservada.",
        title=document_revision.title,
        reference=document_revision.reference,
        description=document_revision.summary,
        url="",
        starts_on=document_revision.effective_from,
        ends_on=document_revision.effective_to,
        content_hash=document_revision.content_hash,
    )

    template = Template.objects.create(
        code="TPL-GUIDE-MIG",
        name="Template de migração",
        description="",
    )
    cycle = Cycle.objects.create(
        code="CYCLE-GUIDE-MIG",
        title="Ciclo de migração",
        slug="cycle-guide-mig",
        mode="CONSOLIDATED",
        scope="INSTITUTIONAL",
        template=template,
        owner=actor,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=actor,
    )
    foundation = Foundation.objects.create(
        cycle=cycle,
        revision=1,
        state="PREPARATION_REVIEW",
        methodology="Método.",
        organizational_strategies="Estratégia.",
        work_plan="Plano de trabalho.",
        work_start=date(2026, 1, 1),
        work_end=date(2026, 6, 30),
        previous_plan_results="Resultados.",
        ict_organization="Organização.",
        execution_capacity="Capacidade.",
        preparation_hash="f" * 64,
        diagnosis_hash="1" * 64,
        created_by=actor,
    )
    campaign = Campaign.objects.create(
        foundation=foundation,
        title="Campanha histórica",
        instructions="Instruções.",
        starts_on=date(2026, 1, 1),
        ends_on=date(2026, 1, 31),
        created_by=actor,
    )
    need = Need.objects.create(
        campaign=campaign,
        code="NEED-GUIDE-MIG",
        unit=unit,
        requester=actor,
        category="SERVICE",
        title="Necessidade histórica",
        description="Descrição.",
        justification="Justificativa.",
        expected_outcome="Resultado.",
        strategic_alignment="Alinhamento textual histórico preservado.",
    )
    plan = Plan.objects.create(
        cycle=cycle,
        kind="CONSOLIDATED",
        code="PDTIC-GUIDE-MIG",
        title="Plano histórico",
        slug="pdtic-guide-mig",
    )
    approved_plan_revision = PlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=date(2026, 1, 1),
        end_date=date(2029, 12, 31),
        next_review=date(2027, 1, 1),
        state="APPROVED",
        presentation="Apresentação aprovada.",
        introduction="Introdução aprovada.",
        content_hash="2" * 64,
        snapshot={"legacy": True},
        snapshot_sha256="3" * 64,
        created_by=actor,
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    review_plan_revision = PlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=2,
        predecessor=approved_plan_revision,
        start_date=date(2026, 1, 1),
        end_date=date(2029, 12, 31),
        next_review=date(2027, 1, 1),
        state="REVIEW",
        presentation="Apresentação em análise.",
        introduction="Introdução em análise.",
        content_hash="4" * 64,
        snapshot={"review": True},
        snapshot_sha256="5" * 64,
        created_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
        decision_recorder=reviewer,
    )
    Plan.objects.filter(pk=plan.pk).update(current_revision=approved_plan_revision)
    objective = Objective.objects.create(code="OETIC-GUIDE-MIG", unit=unit)
    objective_version = ObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=approved_plan_revision,
        origin="PLANNING",
        title="Objetivo de TIC preservado",
        description="Descrição do OETIC.",
        target_description="Resultado mensurável.",
        start_date=date(2026, 1, 1),
        target_date=date(2029, 12, 31),
        owner=actor,
    )
    audit = AuditEvent.objects.create(
        actor=actor,
        actor_identifier=actor.username,
        action="LEGACY_GUIDING_DOCUMENT_EVENT",
        object_type="governance.normativerevision",
        object_id=str(document_revision.pk),
        previous_hash="",
        entry_hash="6" * 64,
    )

    ids = {
        "document": document.pk,
        "document_revision": document_revision.pk,
        "publication": publication.pk,
        "snapshot": published_snapshot.pk,
        "requirement": requirement.pk,
        "need": need.pk,
        "foundation": foundation.pk,
        "approved_plan_revision": approved_plan_revision.pk,
        "review_plan_revision": review_plan_revision.pk,
        "objective": objective.pk,
        "objective_version": objective_version.pk,
        "audit": audit.pk,
    }

    executor = MigrationExecutor(connection)
    executor.migrate(new_targets)
    new_apps = executor.loader.project_state(new_targets).apps
    NewCapability = new_apps.get_model("core", "Capability")
    NewAccessRole = new_apps.get_model("core", "AccessRole")
    NewAuditEvent = new_apps.get_model("core", "AuditEvent")
    NewDocument = new_apps.get_model("governance", "GuidingDocument")
    NewDocumentRevision = new_apps.get_model("governance", "GuidingDocumentRevision")
    NewPublication = new_apps.get_model("governance", "Publication")
    NewSnapshot = new_apps.get_model("governance", "PublishedSnapshot")
    NewRequirement = new_apps.get_model("compliance", "BaselineRequirementSnapshot")
    NewNeed = new_apps.get_model("governance", "PlanningNeed")
    NewFoundation = new_apps.get_model("governance", "PlanningFoundationRevision")
    NewPlanRevision = new_apps.get_model("governance", "ICTPlanRevision")
    NewObjective = new_apps.get_model("governance", "ICTStrategicObjective")
    NewObjectiveVersion = new_apps.get_model("governance", "ICTStrategicObjectiveVersion")
    ICTAlignment = new_apps.get_model("governance", "ICTObjectiveAlignment")

    migrated_document = NewDocument.objects.get(pk=ids["document"])
    migrated_revision = NewDocumentRevision.objects.get(pk=ids["document_revision"])
    assert migrated_document.current_revision_id == ids["document_revision"]
    assert migrated_revision.document_id == ids["document"]
    assert migrated_revision.file.name == "governance/normatives/preserved/policy.pdf"
    assert set(migrated_revision.controls.values_list("pk", flat=True)) == {control.pk}
    assert NewPublication.objects.get(pk=ids["publication"]).resource_type == "GUIDING_DOCUMENT"
    assert NewPublication.objects.get(pk=ids["publication"]).slug == "pol-guide-mig"
    assert NewSnapshot.objects.get(pk=ids["snapshot"]).payload == {
        "title": "Política preservada"
    }
    assert NewRequirement.objects.get(pk=ids["requirement"]).source_revision_id == ids[
        "document_revision"
    ]
    assert NewNeed.objects.get(pk=ids["need"]).alignment_rationale == (
        "Alinhamento textual histórico preservado."
    )
    assert NewFoundation.objects.get(pk=ids["foundation"]).state == "PREPARATION_RETURNED"
    assert NewFoundation.objects.get(pk=ids["foundation"]).preparation_hash == ""
    assert NewPlanRevision.objects.get(pk=ids["approved_plan_revision"]).state == "APPROVED"
    returned_revision = NewPlanRevision.objects.get(pk=ids["review_plan_revision"])
    assert returned_revision.state == "RETURNED"
    assert returned_revision.content_hash == ""
    assert returned_revision.snapshot == {}
    assert returned_revision.snapshot_sha256 == ""
    assert NewObjective.objects.filter(pk=ids["objective"]).exists()
    assert NewObjectiveVersion.objects.get(pk=ids["objective_version"]).objective_id == ids[
        "objective"
    ]
    assert not ICTAlignment.objects.exists()
    migrated_role = NewAccessRole.objects.get(pk=access_role.pk)
    assert set(migrated_role.capabilities.values_list("code", flat=True)) == {
        "governance.guiding_documents.manage",
        "governance.guiding_documents.review",
    }
    assert not NewCapability.objects.filter(code__startswith="governance.normatives").exists()
    migrated_audit = NewAuditEvent.objects.get(pk=ids["audit"])
    assert migrated_audit.object_type == "governance.normativerevision"
    assert migrated_audit.entry_hash == "6" * 64
    MigrationExecutor(connection).migrate(new_targets)


def _seed_apocryphal_objectives(apps):
    """Cria, no estado 0026, um OETIC planejado e um apócrifo (origin=LEGACY).

    O apócrifo recebe decisão de governança e acompanhamento de monitoria para
    exercitar a limpeza de referências durante a migração, inclusive dos
    descendentes protegidos do planejamento.
    """
    User = apps.get_model("auth", "User")
    Unit = apps.get_model("core", "OrganizationUnit")
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    Body = apps.get_model("governance", "GovernanceBody")
    Decision = apps.get_model("governance", "GovernanceDecision")
    PerformanceIndicator = apps.get_model("governance", "PerformanceIndicator")
    Template = apps.get_model("governance", "PlanningTemplate")
    Cycle = apps.get_model("governance", "PlanningCycle")
    Foundation = apps.get_model("governance", "PlanningFoundationRevision")
    Plan = apps.get_model("governance", "ICTPlan")
    Revision = apps.get_model("governance", "ICTPlanRevision")
    Identity = apps.get_model("governance", "ICTStrategicObjective")
    Version = apps.get_model("governance", "ICTStrategicObjectiveVersion")
    Period = apps.get_model("governance", "PlanningMonitoringPeriod")
    Update = apps.get_model("governance", "PlanningObjectiveUpdate")
    Commitment = apps.get_model("governance", "PlanningIndicatorCommitment")
    IndicatorMeasurement = apps.get_model("governance", "IndicatorMeasurement")
    MeasurementLink = apps.get_model("governance", "PlanningIndicatorMeasurement")
    Goal = apps.get_model("governance", "PlanningGoal")
    Action = apps.get_model("governance", "PlanningAction")
    ActionUpdate = apps.get_model("governance", "PlanningActionUpdate")
    Milestone = apps.get_model("governance", "PlanningMilestone")
    BudgetItem = apps.get_model("governance", "PlanningBudgetItem")
    BudgetExecution = apps.get_model("governance", "PlanningBudgetExecution")
    Risk = apps.get_model("governance", "PlanningRisk")
    RiskUpdate = apps.get_model("governance", "PlanningRiskUpdate")

    owner = User.objects.create(username="apocryphal-owner")
    unit = Unit.objects.create(code="MIG-APOCRIFO", name="Unidade da migração de objetivos")
    body = Body.objects.create(
        code="BODY-APOCRIFO",
        name="Comitê da migração de objetivos",
        mandate="Deliberar.",
        chair=owner,
    )
    template = Template.objects.create(
        code="TPL-APOCRIFO",
        name="Template da migração de objetivos",
        description="",
    )
    cycle = Cycle.objects.create(
        code="CYCLE-APOCRIFO",
        title="Ciclo da migração de objetivos",
        mode="CONSOLIDATED",
        scope="INSTITUTIONAL",
        template=template,
        owner=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=owner,
    )
    plan = Plan.objects.create(
        cycle=cycle,
        kind="CONSOLIDATED",
        code="PLAN-APOCRIFO",
        title="Plano consolidado da migração",
    )
    foundation = Foundation.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Método.",
        organizational_strategies="Estratégia.",
        work_plan="Plano de trabalho.",
        work_start=date(2026, 1, 1),
        work_end=date(2026, 6, 30),
        previous_plan_results="Resultados.",
        ict_organization="TIC.",
        execution_capacity="Capacidade.",
        created_by=owner,
    )
    revision = Revision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=date(2026, 1, 1),
        end_date=date(2029, 12, 31),
        next_review=date(2028, 12, 31),
        presentation="Apresentação.",
        introduction="Introdução.",
        created_by=owner,
    )
    planned_identity = Identity.objects.create(code="OETIC-PLAN-MIG", unit=unit)
    planned_version = Version.objects.create(
        objective=planned_identity,
        plan_revision=revision,
        origin="PLANNING",
        title="Objetivo planejado",
        description="Definição vinculada ao plano.",
        target_description="Resultado planejado.",
        start_date=date(2026, 1, 1),
        target_date=date(2029, 12, 31),
        owner=owner,
    )
    apocryphal_identity = Identity.objects.create(code="OETIC-LEG-MIG", unit=unit)
    apocryphal_version = Version.objects.create(
        objective=apocryphal_identity,
        origin="LEGACY",
        title="Objetivo apócrifo",
        description="Definição fora de plano.",
        target_description="Resultado fora de plano.",
        start_date=date(2026, 1, 1),
        target_date=date(2027, 12, 31),
        owner=owner,
    )
    decision = Decision.objects.create(
        reference="DEC-APOCRIFO",
        title="Decisão vinculada ao apócrifo",
        unit=unit,
        decision_body=body,
        decided_on=date(2026, 3, 1),
        decision="Decidir.",
        rationale="Histórico.",
        owner=owner,
        objective=apocryphal_identity,
        evidence_url="",
    )
    period = Period.objects.create(
        plan_revision=revision,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
        due_date=date(2026, 4, 10),
    )
    update = Update.objects.create(
        period=period,
        objective_version=apocryphal_version,
        status="AT_RISK",
        progress_percent=40,
        narrative="Acompanhamento do objetivo apócrifo.",
        updated_by=owner,
    )
    indicator_unit = ReferenceValue.objects.create(
        kind="INDICATOR_UNIT",
        code="PERCENT-APOCRYPHAL",
        label="Percentual",
        description="",
    )
    indicator = PerformanceIndicator.objects.create(
        code="KPI-APOCRYPHAL",
        name="Indicador do objetivo apócrifo",
        description="Indicador usado para exercitar a limpeza de monitoria.",
        direction="AT_LEAST",
        target_value=Decimal("90.00"),
        periodicity="QUARTERLY",
        calculation_method="Cálculo.",
        owner=owner,
        unit=unit,
        unit_of_measure=indicator_unit,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        definition_hash="a" * 64,
        objective=planned_identity,
    )
    commitment = Commitment.objects.create(
        plan_revision=revision,
        objective=apocryphal_version,
        indicator=indicator,
        target_value=Decimal("90.00"),
        target_date=date(2027, 12, 31),
        definition_snapshot={},
        definition_hash="a" * 64,
    )
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=period.period_start,
        period_end=period.period_end,
        actual_value=Decimal("88.00"),
        measured_by=owner,
    )
    measurement_link = MeasurementLink.objects.create(
        period=period,
        commitment=commitment,
        measurement=measurement,
        updated_by=owner,
    )
    goal = Goal.objects.create(
        plan_revision=revision,
        code="META-APOCRYPHAL",
        title="Meta do objetivo apócrifo",
        description="Meta descendente.",
        target_description="Resultado.",
        target_date=date(2027, 12, 31),
        owner=owner,
        strategic_objective=apocryphal_version,
    )
    action = Action.objects.create(
        plan_revision=revision,
        goal=goal,
        code="ACAO-APOCRYPHAL",
        title="Ação do objetivo apócrifo",
        description="Ação descendente.",
        owner=owner,
        planned_start=date(2026, 1, 1),
        planned_end=date(2027, 12, 31),
    )
    milestone = Milestone.objects.create(
        plan_revision=revision,
        action=action,
        title="Marco descendente",
        due_date=date(2027, 6, 30),
        acceptance_criteria="Critério.",
    )
    budget_item = BudgetItem.objects.create(
        plan_revision=revision,
        action=action,
        fiscal_year=2026,
        category="Infraestrutura",
        planned_amount=Decimal("100.00"),
    )
    budget_execution = BudgetExecution.objects.create(
        period=period,
        budget_item=budget_item,
        committed_amount=Decimal("100.00"),
        executed_amount=Decimal("50.00"),
        updated_by=owner,
    )
    risk = Risk.objects.create(
        plan_revision=revision,
        action=action,
        code="RISCO-APOCRYPHAL",
        title="Risco descendente",
        description="Risco.",
        probability=2,
        impact=3,
        response="ACCEPT",
        treatment="Monitorar.",
        owner=owner,
        due_date=date(2027, 6, 30),
    )
    risk_update = RiskUpdate.objects.create(
        period=period,
        risk=risk,
        status="OPEN",
        probability=2,
        impact=3,
        narrative="Atualização do risco.",
        updated_by=owner,
    )
    action_update = ActionUpdate.objects.create(
        period=period,
        action=action,
        status="PLANNED",
        progress_percent=0,
        narrative="Atualização da ação.",
        updated_by=owner,
    )
    return {
        "owner": owner.pk,
        "planned_identity": planned_identity.pk,
        "planned_version": planned_version.pk,
        "apocryphal_identity": apocryphal_identity.pk,
        "apocryphal_version": apocryphal_version.pk,
        "decision": decision.pk,
        "period": period.pk,
        "update": update.pk,
        "commitment": commitment.pk,
        "measurement": measurement.pk,
        "measurement_link": measurement_link.pk,
        "goal": goal.pk,
        "action": action.pk,
        "milestone": milestone.pk,
        "budget_item": budget_item.pk,
        "budget_execution": budget_execution.pk,
        "risk": risk.pk,
        "risk_update": risk_update.pk,
        "action_update": action_update.pk,
    }


@pytest.mark.django_db(transaction=True)
def test_objectives_require_plan_migration_deletes_apocryphal_definitions():
    old_target = [("governance", "0026_recompute_review_content_hashes")]
    new_target = [("governance", "0027_objectives_require_plan")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    old_apps = executor.loader.project_state(old_target).apps

    ids = _seed_apocryphal_objectives(old_apps)
    # Executor novo: o loader do original ainda marca 0027 como aplicada.
    MigrationExecutor(connection).migrate(new_target)
    new_apps = MigrationExecutor(connection).loader.project_state(new_target).apps
    NewIdentity = new_apps.get_model("governance", "ICTStrategicObjective")
    NewVersion = new_apps.get_model("governance", "ICTStrategicObjectiveVersion")
    NewDecision = new_apps.get_model("governance", "GovernanceDecision")
    NewUpdate = new_apps.get_model("governance", "PlanningObjectiveUpdate")
    NewPeriod = new_apps.get_model("governance", "PlanningMonitoringPeriod")
    NewCommitment = new_apps.get_model("governance", "PlanningIndicatorCommitment")
    NewIndicatorMeasurement = new_apps.get_model("governance", "IndicatorMeasurement")
    NewMeasurementLink = new_apps.get_model("governance", "PlanningIndicatorMeasurement")
    NewGoal = new_apps.get_model("governance", "PlanningGoal")
    NewAction = new_apps.get_model("governance", "PlanningAction")
    NewActionUpdate = new_apps.get_model("governance", "PlanningActionUpdate")
    NewMilestone = new_apps.get_model("governance", "PlanningMilestone")
    NewBudgetItem = new_apps.get_model("governance", "PlanningBudgetItem")
    NewBudgetExecution = new_apps.get_model("governance", "PlanningBudgetExecution")
    NewRisk = new_apps.get_model("governance", "PlanningRisk")
    NewRiskUpdate = new_apps.get_model("governance", "PlanningRiskUpdate")

    assert not NewIdentity.objects.filter(pk=ids["apocryphal_identity"]).exists()
    assert not NewVersion.objects.filter(pk=ids["apocryphal_version"]).exists()
    assert NewVersion.objects.filter(pk=ids["planned_version"]).exists()
    assert NewIdentity.objects.filter(pk=ids["planned_identity"]).exists()
    assert NewDecision.objects.get(pk=ids["decision"]).objective_id is None
    assert not NewUpdate.objects.filter(pk=ids["update"]).exists()
    assert NewPeriod.objects.filter(pk=ids["period"]).exists()
    for model, key in (
        (NewCommitment, "commitment"),
        (NewMeasurementLink, "measurement_link"),
        (NewGoal, "goal"),
        (NewAction, "action"),
        (NewActionUpdate, "action_update"),
        (NewMilestone, "milestone"),
        (NewBudgetItem, "budget_item"),
        (NewBudgetExecution, "budget_execution"),
        (NewRisk, "risk"),
        (NewRiskUpdate, "risk_update"),
    ):
        assert not model.objects.filter(pk=ids[key]).exists()
    assert NewIndicatorMeasurement.objects.filter(pk=ids["measurement"]).exists()
    with pytest.raises(FieldDoesNotExist):
        NewVersion._meta.get_field("origin")


@pytest.mark.django_db(transaction=True)
def test_objectives_require_plan_migration_blocks_on_indicators_scoped_to_apocryphal():
    old_target = [("governance", "0026_recompute_review_content_hashes")]
    new_target = [("governance", "0027_objectives_require_plan")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    old_apps = executor.loader.project_state(old_target).apps

    ids = _seed_apocryphal_objectives(old_apps)
    User = old_apps.get_model("auth", "User")
    Unit = old_apps.get_model("core", "OrganizationUnit")
    ReferenceValue = old_apps.get_model("governance", "ReferenceValue")
    Service = old_apps.get_model("governance", "Service")
    Identity = old_apps.get_model("governance", "ICTStrategicObjective")
    Indicator = old_apps.get_model("governance", "PerformanceIndicator")

    owner = User.objects.get(pk=ids["owner"])
    unit = Unit.objects.get(code="MIG-APOCRIFO")
    indicator_unit = ReferenceValue.objects.create(
        kind="INDICATOR_UNIT",
        code="PERCENT-APOCRIFO",
        label="Percentual",
        description="",
    )
    service = Service.objects.create(
        name="Serviço do indicador bloqueante",
        slug="servico-indicador-bloqueante",
        service_type="BUSINESS",
        description="Serviço para reescopar o indicador.",
        audience="Interna",
        request_instructions="",
        request_url="",
        service_hours="",
        support_contact="",
        unit=unit,
    )
    Indicator.objects.create(
        code="KPI-BLOQUEIO",
        name="Indicador escopado ao apócrifo",
        description="Indicador cujo único escopo é o objetivo fora de plano.",
        direction="AT_LEAST",
        target_value=Decimal("90.00"),
        periodicity="MONTHLY",
        calculation_method="Cálculo.",
        deduction_rule="",
        owner=owner,
        unit=unit,
        unit_of_measure=indicator_unit,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        definition_hash="c" * 64,
        objective=Identity.objects.get(pk=ids["apocryphal_identity"]),
    )

    with pytest.raises(RuntimeError, match="KPI-BLOQUEIO"):
        MigrationExecutor(connection).migrate(new_target)

    blocked = Indicator.objects.get(code="KPI-BLOQUEIO")
    blocked.objective = None
    blocked.service = service
    blocked.save()
    MigrationExecutor(connection).migrate(new_target)
    new_apps = MigrationExecutor(connection).loader.project_state(new_target).apps
    NewVersion = new_apps.get_model("governance", "ICTStrategicObjectiveVersion")
    NewIndicator = new_apps.get_model("governance", "PerformanceIndicator")
    assert NewVersion.objects.count() == 1
    assert NewVersion.objects.filter(plan_revision__isnull=True).exists() is False
    migrated_indicator = NewIndicator.objects.get(code="KPI-BLOQUEIO")
    assert migrated_indicator.objective_id is None
    assert migrated_indicator.service_id == service.pk
