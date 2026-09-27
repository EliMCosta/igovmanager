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
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Criticality,
    ExerciseOutcome,
    GovernanceRisk,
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
from tests.support.client import without_analysis, without_analysis_html
from tests.support.it_processes import governance_objective as governance_objective
from tests.support.it_processes import make_process as make_process
from tests.support.it_processes import reference as reference
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective


@pytest.mark.django_db
def test_apqc_hierarchy_supports_five_levels_and_incremental_classification(unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    parent = None
    nodes = []
    for index, _level in enumerate(ITProcess.ClassificationLevel.values):
        node = make_process(unit, owner, code=f"PCF-{index}", parent=parent)
        node.full_clean()
        nodes.append(node)
        parent = node
    for node, level in zip(nodes, ITProcess.ClassificationLevel.values, strict=True):
        node.classification_level = level
        node.full_clean()
        node.save()
    for node in nodes:
        node.refresh_from_db()
        node.full_clean()
    # Existing local process codes and operational categories are independent of PCF.
    assert nodes[2].code == "PCF-2"
    assert nodes[2].category.code == "OPERATION"
    root_process = make_process(unit, owner, code="ROOT", classification_level="PROCESS")
    root_process.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize("child_level", ["CATEGORY", "PROCESS", "ACTIVITY", "TASK"])
def test_apqc_hierarchy_rejects_skipped_or_reversed_levels(unit, user_factory, child_level):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    parent = make_process(unit, owner, classification_level="CATEGORY")
    child = make_process(unit, owner, code="CHILD", parent=parent)
    child.classification_level = child_level
    with pytest.raises(ValidationError) as exc:
        child.full_clean()
    assert "parent" in exc.value.message_dict


@pytest.mark.django_db
def test_apqc_hierarchy_protects_children_and_task_leaves(unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    parent = make_process(unit, owner, classification_level="PROCESS")
    child = make_process(unit, owner, code="CHILD", parent=parent, classification_level="ACTIVITY")
    for level in ["", "CATEGORY", "TASK"]:
        parent.classification_level = level
        with pytest.raises(ValidationError) as exc:
            parent.full_clean()
        assert "classification_level" in exc.value.message_dict
    child.classification_level = "TASK"
    child.parent = None
    child.full_clean()
    child.save()
    leaf_child = make_process(unit, owner, code="LEAF-CHILD", parent=child)
    with pytest.raises(ValidationError) as exc:
        leaf_child.full_clean()
    assert "parent" in exc.value.message_dict
    with pytest.raises(ValidationError) as exc:
        child.full_clean()
    assert "classification_level" in exc.value.message_dict


@pytest.mark.django_db
def test_apqc_api_mapping_and_parent_updates(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    parent = make_process(unit, owner, classification_level="PROCESS_GROUP")
    process = make_process(unit, owner, code="MAPPED", parent=parent)
    client.force_login(owner)
    url = f"/api/v1/portfolio/processes/{process.pk}/"
    for data, field in [
        ({"apqc_edition": "Cross-Industry"}, "apqc_version"),
        (
            {"apqc_edition": "Cross-Industry", "apqc_version": "8.0", "apqc_element_id": "12345"},
            "classification_level",
        ),
        (
            {
                "classification_level": "PROCESS",
                "apqc_edition": "Cross-Industry",
                "apqc_version": "8.0",
                "apqc_element_id": "8.1.1",
            },
            "apqc_element_id",
        ),
        ({"classification_level": "ACTIVITY"}, "parent"),
    ]:
        response = client.patch(url, data, content_type="application/json")
        assert response.status_code == 400, response.content
        assert field in response.json()["error"]["detail"]
    mapping = {
        "classification_level": "PROCESS",
        "apqc_edition": "Cross-Industry",
        "apqc_version": "8.0",
        "apqc_element_id": "12345",
    }
    response = client.patch(url, mapping, content_type="application/json")
    assert response.status_code == 200, response.content
    for field, value in mapping.items():
        assert response.json()[field] == value
    response = client.patch(url, {"purpose": "Updated purpose"}, content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["apqc_element_id"] == "12345"
    unclassified_parent = make_process(unit, owner, code="UNCLASSIFIED")
    response = client.patch(url, {"parent": str(unclassified_parent.pk)}, content_type="application/json")
    assert response.status_code == 400
    process.refresh_from_db()
    assert process.parent_id == parent.pk
    for level in ["", "PROCESS"]:
        response = client.patch(
            f"/api/v1/portfolio/processes/{parent.pk}/",
            {"classification_level": level},
            content_type="application/json",
        )
        assert response.status_code == 400, response.content
        parent.refresh_from_db()
        assert parent.classification_level == "PROCESS_GROUP"
    response = client.patch(url, {"apqc_element_id": ""}, content_type="application/json")
    assert response.status_code == 400
    response = client.patch(
        url, {"apqc_edition": "", "apqc_version": "", "apqc_element_id": ""}, content_type="application/json"
    )
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_apqc_process_form_and_catalog(client, unit, user_factory):
    from django.forms.models import model_to_dict

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    process = make_process(unit, owner)
    client.force_login(owner)
    url = reverse("management:process-edit", args=[process.pk])
    response = client.get(url)
    assert response.status_code == 200
    for field in ["classification_level", "apqc_edition", "apqc_version", "apqc_element_id"]:
        assert f'name="{field}"' in without_analysis_html(response.content.decode())
    data = model_to_dict(process)
    data = {key: value for key, value in data.items() if value is not None}
    data.update(
        classification_level="PROCESS",
        apqc_edition="Cross-Industry",
        apqc_version="8.0",
        apqc_element_id="12345",
    )
    response = client.post(url, data)
    assert response.status_code == 302, response.context["form"].errors
    process.refresh_from_db()
    assert process.apqc_element_id == "12345"
    for target in [
        reverse("management:process-detail", args=[process.pk]),
        reverse("management:process-list"),
    ]:
        response = client.get(target)
        assert response.status_code == 200
        assert "12345" in without_analysis_html(response.content.decode())
    data["apqc_version"] = ""
    response = client.post(url, data)
    assert response.status_code == 200
    assert "apqc_version" in response.context["form"].errors
    process.refresh_from_db()
    assert process.apqc_version == "8.0"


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
    component = ConfigurationItem.objects.create(
        name="Balanceador",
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
    assert (
        client.post("/api/v1/portfolio/processes/", payload, content_type="application/json").status_code
        == 403
    )

    other_assignment = RoleAssignment.objects.create(
        user=architect,
        role=Role.SERVICE_ARCHITECT,
        unit=other_unit,
    )
    response = client.post("/api/v1/portfolio/processes/", payload, content_type="application/json")
    assert response.status_code == 201, response.json()
    process = ITProcess.objects.get(code="PRC-API")
    assert response.json()["services"] == [str(service.pk)]
    assert process_services(process).get() == service

    other_assignment.delete()
    response = client.patch(
        f"/api/v1/portfolio/processes/{process.pk}/",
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
        f"/api/v1/portfolio/processes/{parent.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert "subprocessos" in str(response.json()).casefold()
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
    content = without_analysis_html(response.content.decode())
    assert response.status_code == 200
    expected_navigation_order = (
        ">Tarefas<",
        '<span class="sidebar-label">Governança</span>',
        ">Visão geral<",
        ">Arquitetura Empresarial<",
        '<span class="sidebar-label">Gestão</span>',
        ">Gestão de serviços<",
        ">Lançamentos<",
        ">Indicadores e IMR<",
        ">Mudanças<",
        ">Continuidade<",
        ">Topologia e impacto<",
        '<span class="sidebar-label">Portfólio</span>',
        ">Serviços<",
        ">Produtos<",
        ">Itens de configuração<",
        ">Processos<",
    )
    navigation_positions = [content.index(item) for item in expected_navigation_order]
    assert navigation_positions == sorted(navigation_positions)
    # Destinations the architect cannot read stay out of the sidebar.
    for hidden in (
        ">Documentos direcionadores<",
        ">Decisões e supervisão<",
        ">Organização<",
        ">Estratégia de TI<",
        ">Riscos<",
        ">Contratos<",
        '<span class="sidebar-label">Operação</span>',
    ):
        assert hidden not in content
    management_start = content.index('<span class="sidebar-label">Gestão</span>')
    portfolio_start = content.index('<span class="sidebar-label">Portfólio</span>')
    assert ">Topologia e impacto<" in content[management_start:portfolio_start]
    assert ">Tarefas<" not in content[management_start:portfolio_start]
    assert ">Tarefas<" in content[:management_start]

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
    assert without_analysis(response.url) == reverse("management:process-detail", args=[process.pk])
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
    plan_execution(continuity=plan)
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
    first_component = ConfigurationItem.objects.create(
        name="Componente A",
        description="Primeiro alvo.",
        unit=unit,
    )
    second_component = ConfigurationItem.objects.create(
        name="Componente B",
        description="Segundo alvo.",
        unit=unit,
    )
    for component in (first_component, second_component):
        TopologyEdge.objects.create(
            source=child.topology_node, target=component.topology_node, relation=RelationKind.DEPENDS_ON
        )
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
    content = without_analysis_html(response.content.decode())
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
    assert "Serviço publicado" not in without_analysis_html(response.content.decode())


@pytest.mark.django_db
def test_process_detail_shows_governance_links(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    process = make_process(unit, owner)
    governance_objective(
        code="OBJ-1",
        title="Melhorar a operação",
        description="Objetivo relacionado.",
        unit=unit,
        owner=owner,
        start_date=timezone.localdate(),
        target_date=timezone.localdate() + timedelta(days=180),
        target_description="Operação aprimorada.",
        processes=[process],
    )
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
    content = without_analysis_html(
        client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    )
    assert "Melhorar a operação" in content
    assert "Interrupção do processo" in content


@pytest.mark.django_db
def test_process_governance_relations_are_scoped_on_management_and_api_reads(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = make_process(unit, owner, code="PRC-PRIVATE", name="Processo reservado TIC")
    objective = governance_objective(
        code="OBJ-PRIVATE",
        title="Objetivo reservado ADM",
        description="Objetivo de outra unidade.",
        unit=other_unit,
        owner=owner,
        start_date=timezone.localdate(),
        target_date=timezone.localdate() + timedelta(days=180),
        target_description="Resultado reservado.",
        processes=[process],
    )
    risk = GovernanceRisk.objects.create(
        code="RIS-PRIVATE",
        title="Risco reservado ADM",
        description="Risco de outra unidade.",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=other_unit,
        owner=user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit),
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
    process_content = without_analysis_html(
        client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    )
    assert "Processo reservado TIC" in process_content
    assert "Objetivo reservado ADM" not in process_content
    assert "Risco reservado ADM" not in process_content

    client.force_login(adm_reader)
    objective_content = without_analysis_html(
        client.get(reverse("management:objective-detail", args=[objective.pk])).content.decode()
    )
    risk_content = without_analysis_html(
        client.get(reverse("management:risk-detail", args=[risk.pk])).content.decode()
    )
    assert "Objetivo reservado ADM" in objective_content
    assert "Risco reservado ADM" in risk_content
    assert "Processo reservado TIC" not in objective_content
    assert "Processo reservado TIC" not in risk_content

    objective_api = client.get(f"/api/v1/management/strategy/ict-objectives/{objective.pk}/")
    removed_objective_api = client.get(f"/api/v1/governance/objectives/{objective.pk}/")
    risk_api = client.get(f"/api/v1/management/risks/{risk.pk}/")
    assert objective_api.status_code == 200
    assert removed_objective_api.status_code == 404
    assert risk_api.status_code == 200
    assert objective_api.json()["definition"]["processes"] == []
    assert risk_api.json()["processes"] == []


@pytest.mark.django_db
def test_process_context_creation_and_filters(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other = user_factory(role=Role.SERVICE_ARCHITECT, unit=other_unit)
    group = make_process(unit, owner, classification_level="PROCESS_GROUP")
    hidden = make_process(other_unit, other, code="HIDDEN", classification_level="PROCESS_GROUP")
    client.force_login(owner)
    url = reverse("management:process-create") + f"?parent={group.pk}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"].initial["classification_level"] == "PROCESS"
    assert response.context["form"].initial["unit"] == unit.pk
    assert response.context["form"].fields["parent"].disabled
    data = {
        "code": "CHILD-WEB",
        "name": "Child",
        "description": "Description",
        "purpose": "Outcome",
        "category": group.category_id,
        "unit": unit.pk,
        "owner": owner.pk,
        "parent": hidden.pk,
        "classification_level": "PROCESS",
        "criticality": "HIGH",
        "lifecycle": "PLANNED",
        "inputs": "Input",
        "outputs": "Output",
        "next_review": group.next_review.isoformat(),
    }
    response = client.post(url, data)
    assert response.status_code == 302
    child = ITProcess.objects.get(code="CHILD-WEB")
    assert child.parent == group  # The contextual parent cannot be replaced in POST.
    assert without_analysis(response.url) == reverse("management:process-detail", args=[child.pk])
    response = client.get(
        reverse("management:process-list"),
        {
            "parent": group.pk,
            "owner": owner.pk,
            "classification_level": "PROCESS",
            "lifecycle": "",
        },
    )
    assert list(response.context["page"]) == [child]
    for parent_id in (hidden.pk, "invalid"):
        assert client.get(reverse("management:process-create"), {"parent": parent_id}).status_code == 404
        assert client.get(reverse("management:process-list"), {"parent": parent_id}).status_code == 404
    task = make_process(unit, owner, code="LEAF", classification_level="TASK")
    response = client.get(reverse("management:process-detail", args=[task.pk]))
    assert not response.context["can_add_child"]
    assert client.get(reverse("management:process-create"), {"parent": task.pk}).status_code == 404
    response = client.get(reverse("management:process-detail", args=[child.pk]))
    assert response.context["ancestors"] == [group]
    assert response.context["can_edit"]


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["indicator-create", "continuity-create"])
def test_process_related_creation_context(client, unit, other_unit, user_factory, route):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = make_process(unit, owner)
    hidden = make_process(other_unit, owner, code="OTHER")
    client.force_login(owner)
    response = client.get(reverse("management:" + route), {"process": process.pk})
    assert response.status_code == 200
    assert response.context["form"].fields["process"].disabled
    assert response.context["form"].initial["process"] == process.pk
    assert response.context["cancel_url"] == reverse("management:process-detail", args=[process.pk])
    assert client.get(reverse("management:" + route), {"process": hidden.pk}).status_code == 404


@pytest.mark.django_db
def test_managed_services_stay_out_of_impact_and_keep_hidden_links(client, unit, other_unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    process = make_process(unit, architect, code="PRC-CHG", name="Gestão de mudanças")
    local, hidden = (
        Service.objects.create(
            name=name, service_type=ServiceType.BUSINESS, description="Serviço gerido.", unit=service_unit
        )
        for name, service_unit in (("Protocolo", unit), ("Folha", other_unit))
    )
    process.managed_services.add(hidden)
    client.force_login(architect)
    url = f"/api/v1/portfolio/processes/{process.pk}/"
    denied = client.patch(url, {"managed_services": [str(hidden.pk)]}, content_type="application/json")
    assert denied.status_code == 403

    response = client.patch(url, {"managed_services": [str(local.pk)]}, content_type="application/json")
    assert response.status_code == 200, response.json()
    assert response.json()["managed_services"] == [str(local.pk)]
    assert set(process.managed_services.all()) == {local, hidden}
    assert not impacted_it_processes(local.topology_node).exists()
    assert "Protocolo" in client.get(reverse("management:process-detail", args=[process.pk])).text
    assert "PRC-CHG" in client.get(reverse("management:service-detail", args=[local.pk])).text
