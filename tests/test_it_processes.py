from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ContinuityExercise,
    ContinuityPlan,
    Criticality,
    ExerciseOutcome,
    GovernanceRisk,
    ICTObjectiveDefinitionOrigin,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorPeriodicity,
    ITProcess,
    Lifecycle,
    NodeKind,
    PerformanceIndicator,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    Service,
    ServiceType,
    TopologyEdge,
)
from governance.services.oversight import assess_change
from governance.services.publication import approve, prepare_draft, submit_for_review, withdraw
from governance.services.topology import (
    dependency_matrix,
    impacted_it_processes,
    process_services,
    set_process_services,
)


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def legacy_objective(*, code, title, description, unit, owner, start_date, target_date, target_description):
    objective = ICTStrategicObjective.objects.create(code=code, unit=unit)
    ICTStrategicObjectiveVersion.objects.create(
        objective=objective,
        origin=ICTObjectiveDefinitionOrigin.LEGACY,
        title=title,
        description=description,
        owner=owner,
        start_date=start_date,
        target_date=target_date,
        target_description=target_description,
    )
    return objective


def make_process(unit, owner, *, code="PRC-1", name="Gestão de incidentes", **kwargs) -> ITProcess:
    return ITProcess.objects.create(
        code=code,
        name=name,
        description="Processo governado de tecnologia da informação.",
        purpose="Restabelecer a operação de forma controlada.",
        category=reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION"),
        unit=unit,
        owner=owner,
        inputs="Incidentes registrados.",
        outputs="Serviços restabelecidos e registros encerrados.",
        next_review=timezone.localdate() + timedelta(days=180),
        **kwargs,
    )


@pytest.mark.django_db
def test_process_model_hierarchy_review_slug_and_topology_node(unit, other_unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    assert set(
        ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY).values_list("code", "label")
    ) == {
        ("GOVERNANCE", "Governança"),
        ("MANAGEMENT", "Gestão"),
        ("OPERATION", "Operação"),
    }

    parent = make_process(unit, owner, code="PRC-1", name="Operação de TIC")
    child = make_process(unit, owner, code="PRC-2", name="Gestão de incidentes", parent=parent)
    original_slug = child.slug
    child.name = "Gestão integrada de incidentes"
    child.save()
    child.refresh_from_db()
    assert child.slug == original_slug
    assert child.topology_node.kind == NodeKind.IT_PROCESS
    assert child.topology_node.label == "PRC-2 — Gestão integrada de incidentes"

    invalid_parent = ITProcess(
        code="PRC-3",
        name="Processo inválido",
        description="Inválido.",
        purpose="Validar a unidade.",
        category=reference(ReferenceValueKind.PROCESS_CATEGORY, "GOVERNANCE"),
        unit=other_unit,
        owner=owner,
        parent=parent,
        inputs="Entrada.",
        outputs="Saída.",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    with pytest.raises(ValidationError, match="mesma unidade"):
        invalid_parent.full_clean()

    parent.parent = child
    with pytest.raises(ValidationError, match="ciclos"):
        parent.full_clean()

    duplicate = ITProcess(
        code="prc-2",
        name="Código repetido",
        description="Duplicado.",
        purpose="Validar a unicidade.",
        category=reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION"),
        unit=unit,
        owner=owner,
        inputs="Entrada.",
        outputs="Saída.",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    with pytest.raises(ValidationError):
        duplicate.full_clean()

    child.last_review = timezone.localdate()
    child.next_review = timezone.localdate()
    with pytest.raises(ValidationError, match="posterior"):
        child.full_clean()

    child.parent = parent
    child.last_review = None
    child.next_review = timezone.localdate() - timedelta(days=1)
    child.lifecycle = Lifecycle.ACTIVE
    assert child.review_overdue is True
    child.next_review = timezone.localdate() + timedelta(days=30)
    child.lifecycle = Lifecycle.RETIRED
    child.save()
    child.topology_node.refresh_from_db()
    assert child.topology_node.active is False


@pytest.mark.django_db
def test_process_service_edges_drive_topology_matrix_and_hierarchical_impact(
    client,
    unit,
    user_factory,
):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    parent = make_process(unit, owner, code="PRC-1", name="Operação de TIC")
    child = make_process(unit, owner, code="PRC-2", name="Gestão de incidentes", parent=parent)
    business = Service.objects.create(
        name="Atendimento digital",
        service_type=ServiceType.BUSINESS,
        description="Serviço final.",
        unit=unit,
    )
    component = Service.objects.create(
        name="Balanceador",
        service_type=ServiceType.COMPONENT,
        description="Componente técnico.",
        unit=unit,
    )

    set_process_services(child, [business])
    TopologyEdge.objects.create(
        source=business.topology_node,
        target=component.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )

    assert list(process_services(child)) == [business]
    assert list(impacted_it_processes(component.topology_node)) == [
        parent.topology_node,
        child.topology_node,
    ]
    matrix = dependency_matrix()
    child_row = next(row for row in matrix["processes"] if row["node"] == child.topology_node)
    component_index = matrix["dependencies"].index(component.topology_node)
    assert child_row["cells"][component_index] is True

    component.topology_node.label = "=2+2"
    component.topology_node.save(update_fields=["label"])
    client.force_login(owner)
    export = client.get(reverse("management:topology-matrix-export"))
    csv_content = b"".join(export.streaming_content).decode("utf-8-sig")
    assert "'=2+2" in csv_content
    assert ";=2+2;" not in csv_content

    set_process_services(child, [])
    assert not process_services(child).exists()
    assert not TopologyEdge.objects.filter(source=child.topology_node).exists()


@pytest.mark.django_db
def test_process_api_enforces_cross_unit_write_scope_and_preserves_hidden_edges(
    client, unit, other_unit, user_factory
):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    service = Service.objects.create(
        name="Serviço compartilhado",
        service_type=ServiceType.TECHNICAL,
        description="Mantido por outra unidade.",
        unit=other_unit,
    )
    payload = {
        "code": "PRC-API",
        "name": "Gestão de requisições",
        "description": "Processo criado pela API.",
        "purpose": "Atender requisições.",
        "category": str(reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION").pk),
        "unit": str(unit.pk),
        "owner": architect.pk,
        "criticality": Criticality.MEDIUM,
        "lifecycle": Lifecycle.ACTIVE,
        "inputs": "Requisição.",
        "outputs": "Atendimento.",
        "next_review": (timezone.localdate() + timedelta(days=90)).isoformat(),
        "services": [str(service.pk)],
    }
    client.force_login(architect)
    assert client.post("/api/v1/processos/", payload, content_type="application/json").status_code == 403

    other_assignment = RoleAssignment.objects.create(
        user=architect,
        role=Role.SERVICE_ARCHITECT,
        unit=other_unit,
    )
    response = client.post("/api/v1/processos/", payload, content_type="application/json")
    assert response.status_code == 201, response.json()
    process = ITProcess.objects.get(code="PRC-API")
    assert response.json()["services"] == [str(service.pk)]
    assert process_services(process).get() == service

    other_assignment.delete()
    response = client.patch(
        f"/api/v1/processos/{process.pk}/",
        {"services": []},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["services"] == []
    assert process_services(process).get() == service


@pytest.mark.django_db
def test_process_api_rejects_unit_move_that_would_orphan_subprocesses(client, unit, other_unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(
        user=architect,
        role=Role.SERVICE_ARCHITECT,
        unit=other_unit,
    )
    parent = make_process(unit, architect, code="PRC-PARENT", name="Macroprocesso")
    child = make_process(
        unit,
        architect,
        code="PRC-CHILD",
        name="Subprocesso",
        parent=parent,
    )

    client.force_login(architect)
    response = client.patch(
        f"/api/v1/processos/{parent.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert "subprocessos" in str(response.json())
    parent.refresh_from_db()
    child.refresh_from_db()
    assert parent.unit == unit
    assert child.unit == unit
    assert child.parent == parent


@pytest.mark.django_db
def test_management_menu_and_process_crud(client, unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)
    response = client.get(reverse("management:process-list"))
    content = response.content.decode()
    assert response.status_code == 200
    expected_navigation_order = (
        ">Visão geral<",
        "<summary>Governança</summary>",
        ">Visão da governança<",
        ">Planejamento de TIC<",
        ">Decisões e supervisão<",
        ">Organização<",
        ">Documentos direcionadores<",
        "<summary>Gestão</summary>",
        ">Riscos<",
        ">Indicadores e IMR<",
        ">Mudanças<",
        ">Continuidade<",
        ">Desempenho de fornecedores<",
        ">Topologia e impacto<",
        "<summary>Portfólio</summary>",
        ">Serviços<",
        ">Processos<",
        ">Fornecedores<",
        ">Contratos<",
        "<summary>Operação</summary>",
        ">Publicações<",
    )
    navigation_positions = [content.index(item) for item in expected_navigation_order]
    assert navigation_positions == sorted(navigation_positions)
    management_start = content.index("<summary>Gestão</summary>")
    portfolio_start = content.index("<summary>Portfólio</summary>")
    assert ">Topologia e impacto<" in content[management_start:portfolio_start]

    service = Service.objects.create(
        name="Central de serviços",
        service_type=ServiceType.TECHNICAL,
        description="Suporte ao processo.",
        unit=unit,
    )
    response = client.post(
        reverse("management:process-create"),
        {
            "code": "PRC-WEB",
            "name": "Gestão via interface",
            "description": "Processo criado pela interface.",
            "purpose": "Validar o fluxo web.",
            "category": str(reference(ReferenceValueKind.PROCESS_CATEGORY, "MANAGEMENT").pk),
            "unit": str(unit.pk),
            "owner": architect.pk,
            "criticality": Criticality.HIGH,
            "lifecycle": Lifecycle.ACTIVE,
            "inputs": "Entrada.",
            "outputs": "Saída.",
            "next_review": (timezone.localdate() + timedelta(days=120)).isoformat(),
            "services": [str(service.pk)],
        },
    )
    process = ITProcess.objects.get(code="PRC-WEB")
    assert response.status_code == 302
    assert response.url == reverse("management:process-detail", args=[process.pk])
    assert process_services(process).get() == service


@pytest.mark.django_db
def test_indicator_and_continuity_accept_exactly_one_process_or_service(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = make_process(unit, owner, rto_hours=4, rpo_hours=2)
    service = Service.objects.create(
        name="Serviço técnico",
        service_type=ServiceType.TECHNICAL,
        description="Serviço relacionado.",
        unit=unit,
    )
    indicator = PerformanceIndicator(
        code="KPI-PROC",
        name="Tempo de atendimento",
        description="Mede o processo.",
        unit=unit,
        owner=owner,
        process=process,
        management_level="OPERATIONAL",
        nature="PROCESS",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "HOURS"),
        direction=IndicatorDirection.AT_MOST,
        target_value=Decimal("4"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Média do período.",
    )
    indicator.full_clean()
    indicator.save()
    indicator.service = service
    with pytest.raises(ValidationError, match="exatamente um"):
        indicator.full_clean()

    plan = ContinuityPlan(
        code="PC-PROC",
        title="Continuidade do processo",
        process=process,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Interrupção do processo.",
        recovery_procedure="Restabelecer os serviços sustentadores.",
        communication_plan="Acionar responsáveis.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    plan.full_clean()
    plan.save()
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        occurred_on=timezone.localdate(),
        led_by=owner,
        outcome=ExerciseOutcome.SUCCESS,
        achieved_rto_hours=Decimal("3.5"),
        achieved_rpo_hours=Decimal("2.5"),
    )
    assert plan.target == process
    assert exercise.met_rto is True
    assert exercise.met_rpo is False

    plan.service = service
    with pytest.raises(ValidationError, match="exatamente um"):
        plan.full_clean()


@pytest.mark.django_db
def test_process_criticality_and_hierarchy_drive_change_impact_and_conflicts(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    parent = make_process(
        unit,
        actor,
        code="PRC-MACRO",
        name="Operação crítica",
        criticality=Criticality.CRITICAL,
    )
    child = make_process(
        unit,
        actor,
        code="PRC-SUB",
        name="Tratamento operacional",
        parent=parent,
    )
    first_component = Service.objects.create(
        name="Componente A",
        service_type=ServiceType.COMPONENT,
        description="Primeiro alvo.",
        unit=unit,
    )
    second_component = Service.objects.create(
        name="Componente B",
        service_type=ServiceType.COMPONENT,
        description="Segundo alvo.",
        unit=unit,
    )
    set_process_services(child, [first_component, second_component])
    start = timezone.now() + timedelta(days=1)

    first = ChangeAssessment.objects.create(
        external_reference="CHG-PROC-1",
        title="Alterar componente A",
        description="Mudança com impacto em processo.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=actor,
        requester=actor,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=3,
    )
    first.target_nodes.add(first_component.topology_node)
    assess_change(first, actor, reviewer)
    first.refresh_from_db()
    assert first.impact_score == 5
    assert {item["label"] for item in first.impact_snapshot["processes"]} == {
        "PRC-MACRO — Operação crítica",
        "PRC-SUB — Tratamento operacional",
    }

    second = ChangeAssessment.objects.create(
        external_reference="CHG-PROC-2",
        title="Alterar componente B",
        description="Mudança concorrente no mesmo processo.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=actor,
        requester=actor,
        planned_start=start + timedelta(minutes=30),
        planned_end=start + timedelta(hours=3),
        likelihood=2,
    )
    second.target_nodes.add(second_component.topology_node)
    assess_change(second, actor, reviewer)
    second.refresh_from_db()
    assert second.impact_snapshot["concurrent_changes"][0]["reference"] == "CHG-PROC-1"


@pytest.mark.django_db
def test_process_publication_exposes_only_public_fields_and_published_services(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    published_service = Service.objects.create(
        name="Serviço publicado",
        service_type=ServiceType.BUSINESS,
        description="Visível no portal.",
        unit=unit,
    )
    internal_service = Service.objects.create(
        name="Serviço interno reservado",
        service_type=ServiceType.TECHNICAL,
        description="Não publicado.",
        unit=unit,
    )
    process = make_process(unit, owner, document_url="https://example.test/processo")
    set_process_services(process, [published_service, internal_service])

    service_publication = prepare_draft(published_service, editor)
    submit_for_review(service_publication, editor, publisher)
    approve(service_publication, publisher)
    process_publication = prepare_draft(process, editor)
    submit_for_review(process_publication, editor, publisher)
    snapshot = approve(process_publication, publisher)

    assert "owner" not in snapshot.payload
    assert "unit" not in snapshot.payload
    assert set(snapshot.payload["service_ids"]) == {
        str(published_service.pk),
        str(internal_service.pk),
    }
    response = client.get(process_publication.get_absolute_url())
    content = response.content.decode()
    assert response.status_code == 200
    assert "Serviço publicado" in content
    assert "Serviço interno reservado" not in content
    assert client.get(reverse("public:processes")).status_code == 200
    initial_etag = response["ETag"]
    assert "Last-Modified" not in response
    assert (
        client.get(
            process_publication.get_absolute_url(),
            HTTP_IF_NONE_MATCH=initial_etag,
        ).status_code
        == 304
    )

    withdraw(service_publication, publisher, reason="Serviço retirado do catálogo público.")
    response = client.get(
        process_publication.get_absolute_url(),
        HTTP_IF_NONE_MATCH=initial_etag,
    )
    assert response.status_code == 200
    assert response["ETag"] != initial_etag
    assert "Serviço publicado" not in response.content.decode()


@pytest.mark.django_db
def test_process_detail_shows_governance_links(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = make_process(unit, owner)
    objective = legacy_objective(
        code="OBJ-1",
        title="Melhorar a operação",
        description="Objetivo relacionado.",
        unit=unit,
        owner=owner,
        start_date=timezone.localdate(),
        target_date=timezone.localdate() + timedelta(days=180),
        target_description="Operação aprimorada.",
    )
    objective.versions.get().processes.add(process)
    risk = GovernanceRisk.objects.create(
        code="RIS-1",
        title="Interrupção do processo",
        description="Risco relacionado.",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=unit,
        owner=owner,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Aprimorar controles.",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    risk.processes.add(process)

    client.force_login(owner)
    content = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert "Melhorar a operação" in content
    assert "Interrupção do processo" in content


@pytest.mark.django_db
def test_process_governance_relations_are_scoped_on_management_and_api_reads(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = make_process(unit, owner, code="PRC-PRIVATE", name="Processo reservado TIC")
    objective = legacy_objective(
        code="OBJ-PRIVATE",
        title="Objetivo reservado ADM",
        description="Objetivo de outra unidade.",
        unit=other_unit,
        owner=owner,
        start_date=timezone.localdate(),
        target_date=timezone.localdate() + timedelta(days=180),
        target_description="Resultado reservado.",
    )
    objective.versions.get().processes.add(process)
    risk = GovernanceRisk.objects.create(
        code="RIS-PRIVATE",
        title="Risco reservado ADM",
        description="Risco de outra unidade.",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=other_unit,
        owner=owner,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Tratamento reservado.",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    risk.processes.add(process)
    tic_reader = user_factory(role=Role.VIEWER, unit=unit)
    adm_reader = user_factory(role=Role.VIEWER, unit=other_unit)

    client.force_login(tic_reader)
    process_content = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert "Processo reservado TIC" in process_content
    assert "Objetivo reservado ADM" not in process_content
    assert "Risco reservado ADM" not in process_content

    client.force_login(adm_reader)
    objective_content = client.get(
        reverse("management:objective-detail", args=[objective.pk])
    ).content.decode()
    risk_content = client.get(reverse("management:risk-detail", args=[risk.pk])).content.decode()
    assert "Objetivo reservado ADM" in objective_content
    assert "Risco reservado ADM" in risk_content
    assert "Processo reservado TIC" not in objective_content
    assert "Processo reservado TIC" not in risk_content

    objective_api = client.get(
        f"/api/v1/governanca/planejamento/objetivos-tic/{objective.pk}/"
    )
    removed_objective_api = client.get(f"/api/v1/governanca/objetivos/{objective.pk}/")
    risk_api = client.get(f"/api/v1/governanca/riscos/{risk.pk}/")
    assert objective_api.status_code == 200
    assert removed_objective_api.status_code == 404
    assert risk_api.status_code == 200
    assert objective_api.json()["definition"]["processes"] == []
    assert risk_api.json()["processes"] == []
