"""Objective hierarchy: IT strategic objective → tactical objective → operational objective → action.

Key results (and ambition) exist only on IT strategic objectives; tactical and operational objectives carry
KPIs/KRIs of their own management level.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.models import ICTPlanKind, PlanningMode
from governance.services.planning import create_plan_revision, submit_plan_revision
from tests.support.planning import (
    _approve_plan,
    _approved_foundation,
    _cycle,
    _decision,
    _indicator,
    _revision,
    _strategic_content,
    _tactical_content,
    _tactical_plan,
)
from tests.support.project_workspace import project_setup as _fixture_project_setup
from work.models import PlanningActionProjectLink
from work.planning import supported_key_results
from work.ppm_models import Program

pytestmark = pytest.mark.django_db
project_setup = _fixture_project_setup


def _program(owner, code="PRG-001"):
    today = timezone.localdate()
    return Program.objects.create(
        code=code,
        title="Programa de resiliência",
        description="Iniciativas de resiliência.",
        objective="Serviços resilientes.",
        manager=owner,
        planned_start=today,
        planned_end=today + timedelta(days=365),
        created_by=owner,
    )


def test_single_parent_level_match_and_ambition_only_on_strategic_key_results(unit, user_factory):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="HIER-1")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED), foundation, manager)
    objective, key_result = _strategic_content(revision, manager)
    # A consolidated plan holds every level in one revision.
    action, _, _ = _tactical_content(revision, objective, need, manager)
    operational = action.operational_objective
    tactical = operational.tactical_objective
    assert action.strategic_objective == objective
    assert operational.goals.get().level == "OPERATIONAL"
    assert operational.indicator_commitments.get().level == "OPERATIONAL"

    base = {
        "plan_revision": revision,
        "baseline_value": Decimal("1"),
        "target_value": Decimal("2"),
        "target_date": revision.end_date,
    }
    kpi = _indicator(key_result.indicator, "IND-TAT-XYZ", "TACTICAL")
    with pytest.raises(ValidationError, match="exatamente um objetivo"):
        m.PlanningIndicatorCommitment.objects.create(indicator=kpi, **base)
    with pytest.raises(ValidationError, match="exatamente um objetivo"):
        m.PlanningIndicatorCommitment.objects.create(
            indicator=kpi, objective=objective, tactical_objective=tactical, **base
        )
    strategic_level = _indicator(key_result.indicator, "IND-EST-XYZ", "STRATEGIC")
    with pytest.raises(ValidationError, match="nível de gestão do indicador"):
        m.PlanningIndicatorCommitment.objects.create(
            indicator=strategic_level, tactical_objective=tactical, **base
        )
    with pytest.raises(ValidationError, match="podem ser aspiracionais"):
        m.PlanningIndicatorCommitment.objects.create(
            indicator=kpi, tactical_objective=tactical, ambition="ASPIRATIONAL", **base
        )
    m.PlanningIndicatorCommitment.objects.create(
        indicator=strategic_level, objective=objective, ambition="ASPIRATIONAL", **base
    )

    goal = action.goal
    with (
        pytest.raises(ValidationError, match="indicadores da meta devem pertencer ao objetivo da meta"),
        transaction.atomic(),
    ):
        goal.indicator_commitments.add(key_result)
    with pytest.raises(ValidationError, match="exatamente um objetivo"):
        m.PlanningGoal.objects.create(
            plan_revision=revision,
            code="META-SEM-PAI",
            title="Meta sem objetivo",
            description="Sem pai.",
            target_description="Nada.",
            target_date=revision.end_date,
            owner=manager,
        )
    # The database enforces a single parent even when validation is bypassed.
    with pytest.raises(IntegrityError), transaction.atomic():
        m.PlanningGoal.objects.filter(pk=goal.pk).update(strategic_objective=objective)
    with pytest.raises(IntegrityError), transaction.atomic():
        m.PlanningIndicatorCommitment.objects.filter(pk=key_result.pk).update(objective=None)


def test_plan_kinds_constrain_the_hierarchy(unit, user_factory):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="HIER-2")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic = _revision(strategic_plan, foundation, manager)
    objective, key_result = _strategic_content(strategic, manager)
    values = {"code": "OT-X", "title": "Tático", "description": "Descrição.", "owner": manager}
    with pytest.raises(ValidationError, match="Objetivos táticos pertencem"):
        m.PlanningTacticalObjective.objects.create(
            plan_revision=strategic, strategic_objective=objective, **values
        )
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("ATA-HIER-2"))
    strategic.refresh_from_db()

    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    successor = _revision(strategic_plan, foundation, manager, predecessor=strategic)
    unlinked_objective, _ = _strategic_content(successor, manager)
    with pytest.raises(ValidationError, match="plano estratégico de TI vinculado"):
        m.PlanningTacticalObjective.objects.create(
            plan_revision=tactical, strategic_objective=unlinked_objective, **values
        )
    action, _, _ = _tactical_content(tactical, objective, need, manager)
    # The macro action stays the optional authorization link of the tactical action.
    assert action.strategic_action.plan_revision == strategic
    with pytest.raises(ValidationError, match="exatamente um objetivo"):
        m.PlanningAction.objects.create(
            plan_revision=tactical,
            goal=action.goal,
            code="ACAO-SEM-OO",
            title="Sem objetivo operacional",
            description="Inválida.",
            owner=manager,
            planned_start=tactical.start_date,
            planned_end=tactical.start_date + timedelta(days=10),
        )
    with pytest.raises(ValidationError, match="objetivos estratégicos de TI da mesma revisão"):
        m.PlanningGoal.objects.create(
            plan_revision=tactical,
            strategic_objective=objective,
            code="META-EST",
            title="Meta estratégica no tático",
            description="Inválida.",
            target_description="Nada.",
            target_date=tactical.end_date,
            owner=manager,
        )


def test_revision_copy_clones_hierarchy_with_programs_and_project_links(project_setup, user_factory):
    _actor, project = project_setup
    link = PlanningActionProjectLink.objects.get(project=project)
    source = link.action.plan_revision
    operational = link.action.operational_objective
    tactical = operational.tactical_objective
    program = _program(link.action.owner)
    m.ICTPlanRevision.objects.filter(pk=source.pk).update(state="DRAFT")
    tactical.programs.add(program)
    operational.refresh_from_db()
    operational.program = program
    operational.save()
    m.ICTPlanRevision.objects.filter(pk=source.pk).update(state="APPROVED")
    with pytest.raises(ValidationError, match="programas do objetivo tático"):
        m.PlanningOperationalObjective(
            plan_revision=source,
            tactical_objective=tactical,
            program=_program(link.action.owner, "PRG-OUTRO"),
            code="OO-X",
            title="X",
            description="X",
            owner=link.action.owner,
        ).full_clean()

    copy = create_plan_revision(source.plan, source.plan.cycle.owner, foundation=source.foundation)

    cloned_action = copy.planningactions.get(code=link.action.code)
    cloned_operational = cloned_action.operational_objective
    cloned_tactical = cloned_operational.tactical_objective
    assert cloned_operational.plan_revision == cloned_tactical.plan_revision == copy
    assert cloned_operational.pk != operational.pk and cloned_tactical.pk != tactical.pk
    assert cloned_action.goal.operational_objective == cloned_operational
    assert cloned_operational.program == program
    assert list(cloned_tactical.programs.all()) == [program]
    # Consolidated plan: the strategic objective is cloned into the same revision and remapped.
    assert cloned_tactical.strategic_objective.plan_revision == copy
    assert cloned_tactical.strategic_objective.objective_id == tactical.strategic_objective.objective_id
    assert cloned_action.strategic_objective == cloned_tactical.strategic_objective
    assert PlanningActionProjectLink.objects.filter(action=cloned_action, project=project).exists()


def test_project_key_results_derive_through_the_hierarchy(project_setup, user_factory):
    _actor, project = project_setup
    action = PlanningActionProjectLink.objects.get(project=project).action
    revision = action.plan_revision
    strategic_objective = action.operational_objective.tactical_objective.strategic_objective
    assert action.goal.strategic_objective is None  # Goals of the action are operational now.
    template = m.PerformanceIndicator.objects.create(
        code="KR-HIER",
        name="Satisfação dos usuários",
        description="Pesquisa trimestral",
        objective=strategic_objective.objective,
        owner=action.owner,
        management_level="STRATEGIC",
        nature="OUTCOME",
        unit_of_measure=m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        direction="AT_LEAST",
        target_value=Decimal("90"),
        periodicity=revision.plan.cycle.monitoring_cadence,
        calculation_method="Satisfeitos / respondentes",
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
    revision.refresh_from_db()
    base = {
        "plan_revision": revision,
        "baseline_value": 50,
        "target_value": 90,
        "target_date": revision.end_date,
    }
    key_result = m.PlanningIndicatorCommitment.objects.create(
        objective=strategic_objective, indicator=template, **base
    )
    # A KPI of the action's own operational objective is not a key result.
    m.PlanningIndicatorCommitment.objects.create(
        operational_objective=action.operational_objective,
        indicator=_indicator(template, "KPI-HIER", "OPERATIONAL"),
        **base,
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")

    [row] = supported_key_results(project, user_factory(role=Role.GOVERNANCE_MANAGER))
    assert row["commitment"] == key_result
    assert row["actions"] == [action]


def _separate_tactical_draft(unit, user_factory, suffix):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix=suffix)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    return manager, approver, cycle, foundation, need, strategic, objective


def test_workspace_builds_the_tactical_hierarchy_only_in_tactical_plans(client, unit, user_factory):
    from django.urls import reverse

    from governance.services.planning_workspace import cycle_url

    manager, approver, cycle, foundation, need, strategic, objective = _separate_tactical_draft(
        unit, user_factory, "HIER-UI"
    )
    manager.set_unusable_password()  # Password superusers must enroll MFA before managing.
    manager.save(update_fields=["password"])
    client.force_login(manager)
    create = lambda kind, revision: reverse("management:planning-content-create", args=[kind, revision.pk])  # noqa: E731
    # The IT strategic plan offers key results, strategic goals and macro actions, never tactical objectives.
    for section in ("strategy", "actions"):
        page = client.get(cycle_url(cycle, "plan", revision=strategic, section=section)).content.decode()
        assert create("tactical-objective", strategic) not in page
    strategy = client.get(cycle_url(cycle, "plan", revision=strategic, section="strategy")).content.decode()
    assert f"{create('indicator', strategic)}?objective={objective.pk}" in strategy  # Add key result.
    assert client.get(create("tactical-objective", strategic)).status_code == 404
    form = client.get(create("goal", strategic)).context["form"]
    assert {"tactical_objective", "operational_objective"}.isdisjoint(form.fields)
    assert "ambition" in client.get(create("indicator", strategic)).context["form"].fields
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("ATA-HIER-UI"))
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)

    base = {"description": "Desdobramento.", "owner": manager.pk, "visibility": "PUBLIC", "sort_order": 100}
    response = client.post(
        create("tactical-objective", tactical) + f"?strategic_objective={objective.pk}",
        {**base, "code": "ot-ui", "title": "Serviços resilientes", "strategic_objective": objective.pk},
    )
    assert response.status_code == 302, response.context["form"].errors
    tactical_objective = m.PlanningTacticalObjective.objects.get(plan_revision=tactical, code="OT-UI")
    response = client.post(
        create("operational-objective", tactical),
        {**base, "code": "OO-UI", "title": "Sem ponto único", "tactical_objective": tactical_objective.pk},
    )
    assert response.status_code == 302, response.context["form"].errors
    operational = tactical_objective.operational_objectives.get()

    # Tactical plans hide the strategic parent and the OKR ambition; actions hang from operational objectives.
    assert {"strategic_objective"}.isdisjoint(client.get(create("goal", tactical)).context["form"].fields)
    assert {"objective", "ambition"}.isdisjoint(
        client.get(create("indicator", tactical)).context["form"].fields
    )
    form = client.get(create("action", tactical), {"operational_objective": operational.pk}).context["form"]
    assert not form.fields["operational_objective"].required
    assert str(form["operational_objective"].value()) == str(operational.pk)
    assert str(form["owner"].value()) == str(manager.pk)  # Suggested from the operational objective.
    response = client.post(
        create("action", tactical),
        {
            **base,
            "execution_mode": "DELIVERY",
            "code": "ACAO-UI",
            "title": "Implantar redundância",
            "operational_objective": operational.pk,
            "execution_unit": need.unit_id,
            "needs": [need.pk],
            "planned_start": tactical.start_date,
            "planned_end": tactical.start_date + timedelta(days=30),
            "baseline_status": "PLANNED",
            "baseline_progress_percent": 0,
            "estimated_cost": "0",
            "monitoring_method": "Revisão mensal.",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    action = operational.actions.get()
    assert action.strategic_objective == objective

    page = client.get(cycle_url(cycle, "plan", revision=tactical, section="strategy")).content.decode()
    for text in ("OT-UI", "OO-UI", "ACAO-UI", f"?tactical_objective={tactical_objective.pk}"):
        assert text in page
    assert f"?operational_objective={operational.pk}" in page


def test_api_lists_tactical_and_operational_objectives_by_visibility(client, planning_case, user_factory):
    _manager, _, _, _, _, revision, action = planning_case
    operational = action.operational_objective
    m.PlanningOperationalObjective.objects.filter(pk=operational.pk).update(visibility="RESTRICTED")
    reader = user_factory(role=Role.VIEWER)
    client.force_login(reader)
    tactical_rows = client.get("/api/v1/management/planning/tactical-objectives/").json()
    operational_rows = client.get("/api/v1/management/planning/operational-objectives/").json()
    rows = lambda data: data["results"] if isinstance(data, dict) else data  # noqa: E731
    assert [row["code"] for row in rows(tactical_rows)] == ["OT-001"]
    assert rows(operational_rows) == []
    client.force_login(user_factory(role=None))
    assert client.get("/api/v1/management/planning/tactical-objectives/").status_code in {200, 403}
    response = client.get("/api/v1/management/planning/tactical-objectives/")
    assert response.status_code == 403 or rows(response.json()) == []
