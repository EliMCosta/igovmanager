from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.models import Capability, Role, RoleAssignment
from tests.support.client import without_analysis, without_analysis_html
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
from tests.support.project_workspace import offered_transition as offered_transition
from tests.support.project_workspace import okr_for as okr_for
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import (
    CalendarException,
    KRContribution,
    OKRCheckIn,
    ProjectMember,
    Task,
    TaskDependency,
)
from work.project_queries import outcomes, workspace_data
from work.project_services import (
    ProjectConflict,
    WorkCalendar,
    apply_schedule,
    carry_objective,
    create_baseline,
    decide_change,
    dependency_conflicts,
    emit_okr_reminders,
    move_card,
    save_resource,
    simulate_schedule,
    transition_cycle,
)
from work.services import create_project, create_task, transition_project, transition_task, update_task

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def test_disabled_tasks_preserve_project_gantt_without_links_or_editor(project_setup, client):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    task = task_for(actor, project, "Referência preservada")
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "gantt"]))
    assert response.status_code == 200
    assert all(row["url"] == "" for row in response.context["gantt_data"])
    body = without_analysis_html(response.content.decode())
    assert task.title in body
    assert f'href="{reverse("management:task-detail", args=[task.pk])}"' not in body
    assert "data-gantt-editor-toolbar" not in body
    assert 'id="project-gantt-editor-data"' not in body
    assert "js/gantt-columns.js" in body
    assert f'data-gantt-columns-user="{actor.pk}"' in body
    assert f'data-gantt-columns-project="{project.pk}"' in body


@pytest.mark.parametrize("disabled", [False, True])
def test_kanban_drag_controls_follow_task_availability(project_setup, client, disabled):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    task = task_for(actor, project, "Tarefa no quadro")
    if disabled:
        ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert task.title in body
    assert 'class="project-board-announcement" role="status"' in body
    for marker in ("data-card-handle", 'class="project-card-form"', 'class="project-card-actions"'):
        assert (marker in body) is not disabled


def test_read_only_project_creator_keeps_detail_access_without_membership(
    project_setup, client, user_factory
):
    from work.services import update_project

    actor, project = project_setup
    manager = user_factory(role=actor.role_assignments.get().role)
    project = update_project(actor=actor, project=project, manager=manager)
    project.tasks.filter(structure_type="PACKAGE", assignee=actor).update(assignee=project.manager)
    project.memberships.filter(user=actor).delete()
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.context["detailed"]
    assert not response.context["can_manage"]
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    assert "Novo item do projeto" not in without_analysis_html(response.content.decode())


def test_kanban_execution_without_order_permission(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Executar sem ordenar")
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
            "management.tasks.execute",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert "data-card-handle" in html
    assert offered_transition(html, "IN_PROGRESS")
    assert "Mover para o fim da coluna</option>" not in html
    assert not response.context["rows"][0]["can_order"]
    moved = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]),
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"},
    )
    assert moved.status_code == 200


def test_team_link_uses_assignment_permission(project_setup, client):
    actor, project = project_setup
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "portfolio.projects.assign",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "team"]))
    assert response.status_code == 200
    assert reverse("management:project-edit", args=[project.pk]) in without_analysis_html(
        response.content.decode()
    )


@pytest.mark.parametrize("tab", [None, "work", "kanban", "gantt"])
def test_closed_project_hides_task_creation(project_setup, client, tab):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="CANCELLED", justification="Fim")
    client.force_login(actor)
    url = (
        reverse("management:project-workspace", args=[project.pk, tab])
        if tab
        else reverse("management:project-detail", args=[project.pk])
    )
    response = client.get(url)
    assert response.status_code == 200
    assert not response.context.get("can_create_task", False)
    assert reverse("management:project-task-create", args=[project.pk]) not in without_analysis_html(
        response.content.decode()
    )


@pytest.mark.parametrize("viewer", ["manager", "owner", "member"])
def test_checkin_form_only_offers_authorized_active_results(project_setup, client, user_factory, viewer):
    from work.project_forms import record_form

    actor, project = project_setup
    cycle, objective, result = okr_for(actor, project)
    member = user_factory(role=Role.VIEWER)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    if viewer == "owner":
        result.owner = member
        result.save()
    user = actor if viewer == "manager" else member
    client.force_login(user)
    response = client.get(reverse("management:project-records", args=[project.pk, "check-ins"]))
    assert response.status_code == 200
    assert response.context["can_add"] == (viewer != "member")
    form = record_form("check-ins", actor=user, project=project)
    assert list(form.fields["key_result"].queryset) == ([result] if viewer != "member" else [])
    transition_cycle(actor=actor, cycle=cycle, action="close", justification="Avaliação final")
    form = record_form("check-ins", actor=user, project=project)
    assert not form.fields["key_result"].queryset.exists()


def test_hierarchy_rollup_and_execution_exclude_groups_and_milestones(project_setup):
    actor, project = project_setup
    package = task_for(
        actor, project, "Entrega", structure_type="PACKAGE", acceptance_criteria="Entrega aceita"
    )
    activity = task_for(actor, project, "Executar", parent=package)
    child = task_for(actor, project, "Subtarefa", parent=activity)
    milestone = task_for(
        actor,
        project,
        "Aceite",
        structure_type="MILESTONE",
        start_date=timezone.localdate(),
        due_date=timezone.localdate(),
        acceptance_criteria="Homologado",
        parent=package,
    )
    assert project.progress_percent == 0
    transition_task(actor=actor, task=child, action="done")
    activity.refresh_from_db()
    assert activity.status == "DONE"
    assert project.progress_percent == 100
    with pytest.raises(ValidationError, match="calculada"):
        transition_task(actor=actor, task=package, action="done")
    transition_task(actor=actor, task=milestone, action="done")
    package.refresh_from_db()
    assert package.status == "DONE"
    assert package.start_date == min(child.start_date, milestone.start_date)


def test_work_package_dates_follow_activity_boundaries(project_setup):
    actor, project = project_setup
    delivery = project.tasks.get(title="Entrega principal")
    package = task_for(actor, project, "Pacote", structure_type="PACKAGE", parent=delivery)
    today = timezone.localdate()
    first = task_for(
        actor,
        project,
        "Primeira",
        parent=package,
        scheduling_mode="MANUAL",
        start_date=today,
        due_date=today + timedelta(days=2),
    )
    last = task_for(
        actor,
        project,
        "Última",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=today + timedelta(days=4),
        due_date=today + timedelta(days=8),
    )

    def assert_boundaries(start, end):
        package.refresh_from_db()
        assert (package.start_date, package.due_date) == (start, end)
        data = workspace_data(project, actor)
        row = next(row for row in data["tasks"] if row["id"] == str(package.pk))
        assert (row["start"], row["end"]) == (start.isoformat(), end.isoformat())
        from work.gantt_services import editor_data

        row = next(
            row for row in editor_data(actor=actor, project=project)["tasks"] if row["id"] == str(package.pk)
        )
        assert (row["start"], row["end"]) == (start.isoformat(), end.isoformat())

    assert_boundaries(first.start_date, last.due_date)
    update_task(actor=actor, task=first, start_date=today + timedelta(days=1))
    update_task(actor=actor, task=last, due_date=today + timedelta(days=6))
    assert_boundaries(today + timedelta(days=1), today + timedelta(days=6))


def test_hierarchy_rejects_cycles_and_cross_project_parents(project_setup):
    actor, project = project_setup
    a = task_for(actor, project, "A")
    b = task_for(actor, project, "B", parent=a)
    with pytest.raises(ValidationError, match="ciclos"):
        update_task(actor=actor, task=a, parent=b)
    with pytest.raises(ValidationError, match="mesmo projeto"):
        create_task(actor=actor, title="Pessoal", assignee=actor, parent=a)
    with pytest.raises(ValidationError, match="same start|mesma data"):
        task_for(actor, project, "Marco inválido", structure_type="MILESTONE")


@pytest.mark.parametrize("edit", [False, True])
def test_dependency_api_rejects_standalone_predecessor(client, project_setup, edit):
    actor, project = project_setup
    first = task_for(actor, project, "Original predecessor")
    successor = task_for(actor, project, "Successor")
    standalone = create_task(actor=actor, title="Standalone predecessor", assignee=actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/"
    if edit:
        dependency = save_dependency(actor=actor, predecessor=first, successor=successor)
        url += f"{dependency.pk}/"
    client.force_login(actor)
    before = project.activities.count()
    response = (client.patch if edit else client.post)(
        url,
        {
            "predecessor": str(standalone.pk),
            "successor": str(successor.pk),
            "justification": "Invalid link",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    assert project.activities.count() == before
    assert not TaskDependency.objects.filter(predecessor=standalone).exists()
    if edit:
        dependency.refresh_from_db()
        assert dependency.predecessor == first


@pytest.mark.parametrize("standalone_side", ["predecessor", "successor"])
def test_dependency_service_rejects_standalone_tasks(project_setup, standalone_side):
    actor, project = project_setup
    project_task = task_for(actor, project, "Project task")
    standalone = create_task(actor=actor, title="Standalone task", assignee=actor)
    values = {"predecessor": project_task, "successor": project_task, standalone_side: standalone}
    with pytest.raises(ValidationError, match="Dependencies require project tasks|Dependências exigem"):
        save_dependency(actor=actor, **values)
    assert not TaskDependency.objects.exists()


def test_dependency_cycle_date_validation_and_execution_guard(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    a, b, c = [task_for(actor, project, title) for title in "ABC"]
    save_dependency(actor=actor, predecessor=a, successor=b)
    save_dependency(actor=actor, predecessor=b, successor=c, lag=1)
    with pytest.raises(ValidationError, match="ciclo"):
        save_dependency(actor=actor, predecessor=c, successor=a)
    with pytest.raises(ValidationError, match="pendente"):
        transition_task(actor=actor, task=b, action="start")
    transition_task(actor=actor, task=a, action="cancel", justification="Cancelado")
    assert dependency_conflicts(b)
    with pytest.raises(ValidationError, match="pendente"):
        transition_task(actor=actor, task=b, action="done")


def test_dependency_component_and_cross_project_cycle(project_setup):
    from work.project_services import connected_project_ids

    actor, project = project_setup
    others = [
        create_project(
            actor=actor,
            manager=actor,
            code=f"LINK-{index}",
            title=f"Linked {index}",
            description="Test",
            planned_start=project.planned_start,
            planned_end=project.planned_end,
        )
        for index in range(3)
    ]
    a, b, c = task_for(actor, project, "A"), task_for(actor, others[0], "B"), task_for(actor, others[1], "C")
    save_dependency(actor=actor, predecessor=a, successor=b)
    save_dependency(actor=actor, predecessor=b, successor=c)
    lone = [task_for(actor, others[2], title) for title in "XY"]
    save_dependency(actor=actor, predecessor=lone[0], successor=lone[1])
    assert connected_project_ids({project.pk}) == {project.pk, others[0].pk, others[1].pk}
    assert connected_project_ids({others[2].pk}) == {others[2].pk}
    with pytest.raises(ValidationError, match="ciclo"):
        save_dependency(actor=actor, predecessor=c, successor=a)


def test_dependency_respects_actual_completion_and_business_calendar(project_setup):
    actor, project = project_setup
    friday = date(2026, 9, 4)
    calendar = WorkCalendar(project)
    assert calendar.add(friday, 1) == date(2026, 9, 7)
    CalendarException.objects.create(project=project, date=date(2026, 9, 7), working=False, label="Feriado")
    CalendarException.objects.create(project=project, date=date(2026, 9, 5), working=True, label="Plantão")
    calendar = WorkCalendar(project)
    assert calendar.add(friday, 1) == date(2026, 9, 5)
    assert calendar.add(friday, 2) == date(2026, 9, 8)


def test_simulate_apply_atomic_and_stale_proposal(project_setup):
    actor, project = project_setup
    start = timezone.localdate()
    while start.weekday() != 0:
        start += timedelta(days=1)
    a = task_for(actor, project, "A", start_date=start, due_date=start + timedelta(days=1))
    b = task_for(
        actor, project, "B", start_date=start + timedelta(days=2), due_date=start + timedelta(days=3)
    )
    save_dependency(actor=actor, predecessor=a, successor=b)
    proposal = simulate_schedule(
        actor=actor,
        project=project,
        changes={str(a.pk): {"start": start + timedelta(days=2), "end": start + timedelta(days=3)}},
    )
    assert not proposal["conflicts"]
    assert {change["id"] for change in proposal["changes"]} == {str(a.pk), str(b.pk), str(a.parent_id)}
    a.refresh_from_db()
    assert a.start_date == start
    apply_schedule(actor=actor, project=project, token=proposal["token"])
    b.refresh_from_db()
    assert b.start_date == start + timedelta(days=4)
    assert b.due_date == start + timedelta(days=7)
    with pytest.raises(ProjectConflict):
        apply_schedule(actor=actor, project=project, token=proposal["token"])
    baseline = create_baseline(
        actor=actor, project=project, title="Base 1", justification="Planejamento inicial"
    )
    with pytest.raises(ValidationError, match="imutáveis"):
        baseline.save()
    with pytest.raises(ValidationError, match="Revise as alterações do cronograma"):
        update_task(actor=actor, task=a, due_date=start + timedelta(days=10))


def test_fixed_successor_warns_without_moving_executed_dates(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    start = timezone.localdate()
    while start.weekday() != 0:
        start += timedelta(days=1)
    a = task_for(actor, project, "A", start_date=start, due_date=start)
    b = task_for(
        actor, project, "B", start_date=start + timedelta(days=1), due_date=start + timedelta(days=1)
    )
    save_dependency(actor=actor, predecessor=a, successor=b)
    Task.objects.filter(pk=b.pk).update(status="IN_PROGRESS")
    proposal = simulate_schedule(
        actor=actor,
        project=project,
        changes={str(a.pk): {"start": start + timedelta(days=2), "end": start + timedelta(days=2)}},
    )
    assert not proposal["conflicts"] and proposal["warnings"]
    apply_schedule(actor=actor, project=project, token=proposal["token"])
    a.refresh_from_db()
    assert a.start_date == start + timedelta(days=2)
    b.refresh_from_db()
    assert b.start_date == start + timedelta(days=1)


@pytest.mark.parametrize("decreasing,value", [(False, Decimal(25)), (True, Decimal(75))])
def test_okr_independent_measurements_freeze_and_corrections(project_setup, decreasing, value):
    actor, project = project_setup
    cycle, objective, result = okr_for(actor, project, decreasing)
    task = task_for(actor, project, "Tarefa concluída")
    save_resource(
        actor=actor,
        project=project,
        kind="contributions",
        values={"key_result": result, "task": task},
        justification="Tarefa de contribuição",
    )
    transition_task(actor=actor, task=task, action="done")
    assert result.progress is None
    checkin = save_resource(
        actor=actor,
        project=project,
        kind="check-ins",
        values={
            "key_result": result,
            "date": timezone.localdate(),
            "value": value,
            "comment": "Medição",
            "evidence_reference": "Relatório de atendimento",
        },
    )
    assert result.progress == 25
    assert outcomes(project, actor)["execution"] == 100
    assert outcomes(project, actor)["okr_progress"] == 25
    with pytest.raises(ValidationError, match="justificativa"):
        save_resource(
            actor=actor,
            project=project,
            kind="key-results",
            values={"title": "Alterado"},
            instance=result,
        )
    with pytest.raises(ValidationError, match="imutáveis"):
        checkin.save()
    save_resource(
        actor=actor,
        project=project,
        kind="check-ins",
        values={
            "key_result": result,
            "date": checkin.date,
            "value": Decimal(50),
            "comment": "Corrigido",
            "evidence_reference": "Relatório corrigido",
            "corrects": checkin,
        },
    )
    assert result.progress == 50
    transition_cycle(actor=actor, cycle=cycle, action="close", justification="Meta parcialmente atingida")
    cycle.refresh_from_db()
    assert cycle.final_assessment["objectives"][0]["progress"] == 50
    with pytest.raises(ValidationError, match="ativo"):
        save_resource(
            actor=actor,
            project=project,
            kind="check-ins",
            values={
                "key_result": result,
                "date": checkin.date,
                "value": Decimal(60),
                "comment": "Após encerramento",
                "evidence_reference": "Relatório",
            },
        )


def test_okr_coverage_clamping_and_carry(project_setup):
    actor, project = project_setup
    cycle, objective, result = okr_for(actor, project)
    save_resource(
        actor=actor,
        project=project,
        kind="check-ins",
        values={
            "key_result": result,
            "date": timezone.localdate(),
            "value": Decimal(150),
            "comment": "Meta superada",
            "evidence_reference": "Relatório",
        },
    )
    assert result.progress == 100
    second = save_resource(
        actor=actor,
        project=project,
        kind="key-results",
        values={
            "objective": objective,
            "title": "Outro KR",
            "owner": actor,
            "unit_of_measure": result.unit_of_measure,
            "initial_value": Decimal(0),
            "target_value": Decimal(100),
            "direction": "INCREASE",
            "due_date": cycle.end_date,
        },
        justification="Ampliação aprovada",
    )
    assert second.progress is None
    assert objective.progress == 50
    assert objective.measurement_coverage == 50
    target = save_resource(
        actor=actor,
        project=project,
        kind="cycles",
        values={
            "title": "Próximo ciclo",
            "start_date": cycle.end_date + timedelta(days=1),
            "end_date": cycle.end_date + timedelta(days=30),
        },
    )
    copied = carry_objective(actor=actor, objective=objective, target_cycle=target)
    assert copied.original == objective
    assert copied.key_results.count() == 2
    assert not OKRCheckIn.objects.filter(key_result__objective=copied).exists()
    assert not KRContribution.objects.filter(key_result__objective=copied).exists()
    emit_okr_reminders()
    from core.models import Notification

    before = Notification.objects.count()
    emit_okr_reminders()
    assert Notification.objects.count() == before


def test_pending_dependencies_include_only_unmet_requirements(project_setup, client):
    actor, project = project_setup
    successor = task_for(actor, project, "Sucessora")
    for kind in ("FS", "SS", "FF", "SF"):
        predecessor = task_for(actor, project, f"Predecessora {kind}")
        TaskDependency.objects.create(
            predecessor=predecessor, successor=successor, dependency_type=kind, lag=2, created_by=actor
        )
    ready = task_for(actor, project, "Já atendida")
    ready.status = "DONE"
    ready.closed_at = timezone.now() - timedelta(days=10)
    ready.save()
    TaskDependency.objects.create(
        predecessor=ready, successor=successor, dependency_type="FF", created_by=actor
    )
    rows = workspace_data(project, actor)["tasks"]
    pending = next(row for row in rows if row["id"] == str(successor.pk))["pending_dependencies"]
    assert {item["title"] for item in pending} == {
        f"Predecessora {kind}" for kind in ("FS", "SS", "FF", "SF")
    }
    assert {(item["origin"], item["target"], item["lag"]) for item in pending} == {
        ("conclusão", "início", 3),
        ("início", "início", 2),
        ("conclusão", "conclusão", 2),
        ("início", "conclusão", 2),
    }
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    assert f'popovertarget="dependencies-{successor.pk}"' in without_analysis_html(response.content.decode())


def test_cross_project_and_restricted_dependency_access(project_setup, user_factory):
    actor, project = project_setup
    other_owner = user_factory()
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Outro",
        description="Outro",
        manager=other_owner,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    a = task_for(actor, other, "Segredo de outro projeto")
    b = task_for(actor, project, "B")
    save_dependency(actor=actor, predecessor=a, successor=b)
    viewer = user_factory()
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    data = workspace_data(project, viewer)
    assert data["dependencies"] == []
    assert "Segredo" not in str(data)
    row = next(row for row in data["tasks"] if row["id"] == str(b.pk))
    assert row["blocked_by_dependency"]
    assert row["pending_dependencies"] == [{"title": "Tarefa restrita"}]
    with pytest.raises(PermissionDenied):
        simulate_schedule(actor=viewer, project=project, changes={})


def _hand_over_to_requester(change):
    """Changes are decided by someone other than their requester: record another requester."""
    from django.contrib.auth import get_user_model

    requester = get_user_model().objects.create(username=f"requester.{change.pk.hex[:8]}")
    type(change).objects.filter(pk=change.pk).update(created_by=requester)
    change.refresh_from_db()
    return requester


def test_change_approval_applies_concrete_scope_cost_and_preserves_baseline(project_setup):
    actor, project = project_setup
    delivery = task_for(actor, project, "Entrega", structure_type="PACKAGE")
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={
            "justification": "Necessidade",
            "scope": "Escopo inicial",
            "sponsor": "Direção",
            "success_criteria": "Aceite",
        },
    )
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": "Serviço",
            "estimated": Decimal(100),
            "actual": Decimal(0),
        },
    )
    baseline = create_baseline(
        actor=actor, project=project, title="Original", justification="Aprovação inicial"
    )
    snapshot = baseline.snapshot.copy()
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Expandir",
            "justification": "Demanda",
            "scope_impact": "Expansão",
            "schedule_impact": "Sem impacto",
            "cost_impact": "Mais 50",
            "proposed_scope": "Escopo ampliado",
            "cost": cost,
            "proposed_estimated": Decimal(150),
        },
    )
    _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=True, justification="Aprovado")
    charter.refresh_from_db()
    cost.refresh_from_db()
    baseline.refresh_from_db()
    assert charter.scope == "Escopo ampliado"
    assert cost.estimated == 150
    assert baseline.snapshot == snapshot
    with pytest.raises(ValidationError):
        decide_change(actor=actor, change=change, approve=False, justification="Rejeitado")


def test_change_decision_notifies_requester(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Ajustar escopo",
            "justification": "Necessidade",
            "scope_impact": "Pequeno",
            "schedule_impact": "Nenhum",
            "cost_impact": "Nenhum",
            "proposed_scope": "Escopo revisto",
        },
    )
    requester = _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=False, justification="Sem orçamento")
    assert Notification.objects.filter(
        recipient=requester, dedup_key=f"work:change:{change.pk}:decided"
    ).exists()


def test_project_reopen_requires_justification(project_setup):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    project.refresh_from_db()
    assert project.status == "COMPLETED"
    project = transition_project(
        actor=actor, project=project, target_status="ACTIVE", justification="Retomada por nova demanda"
    )
    assert project.status == "ACTIVE"


def test_completing_project_rejects_pending_changes_and_notifies(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Ampliar escopo",
            "justification": "Necessidade",
            "scope_impact": "Médio",
            "schedule_impact": "Nenhum",
            "cost_impact": "Nenhum",
            "proposed_scope": "Escopo ampliado",
        },
    )
    transition_project(actor=actor, project=project, target_status="COMPLETED")
    change.refresh_from_db()
    assert change.state == "REJECTED"
    assert change.decided_by_id == actor.pk
    assert change.decision_note == gettext("Rejected automatically: the project was completed.")
    assert Notification.objects.filter(recipient=actor, dedup_key=f"work:change:{change.pk}:decided").exists()


def test_project_change_rejects_effective_end_before_start(project_setup):
    actor, project = project_setup
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor,
            project=project,
            kind="changes",
            values={
                "title": "Prazo inválido",
                "justification": "Teste",
                "scope_impact": "Nenhum",
                "schedule_impact": "Atraso",
                "cost_impact": "Nenhum",
                "planned_start": project.planned_end,
                "planned_end": project.planned_start,
            },
        )


@pytest.mark.parametrize("tab", ["work", "kanban", "gantt", "okrs", "team", "history", "management"])
def test_workspace_pages_and_api(project_setup, client, tab):
    actor, project = project_setup
    task_for(actor, project, "Preparar entrega")
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, tab]))
    assert response.status_code == 200
    api = client.get(f"/api/v1/portfolio/projects/{project.pk}/work/")
    assert api.status_code == 200
    assert any(row["title"] == "Preparar entrega" for row in api.json()["tasks"])


def test_workspace_summary_uses_filtered_leaves_and_excludes_finished_overdue(project_setup, client):
    actor, project = project_setup
    yesterday = timezone.localdate() - timedelta(days=1)
    package = task_for(actor, project, "Entrega", structure_type="PACKAGE", acceptance_criteria="Aceita")
    task_for(
        actor,
        project,
        "Portal pendente",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
        priority="URGENT",
    )
    done = task_for(
        actor,
        project,
        "Portal entregue",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
    )
    transition_task(actor=actor, task=done, action="start")
    done.refresh_from_db()
    transition_task(actor=actor, task=done, action="done")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "kanban"])
    response = client.get(url)
    assert response.context["workspace_summary"] == {"total": 2, "done": 1, "overdue": 1, "blocked": 0}
    response = client.get(url, {"priority": "URGENT"})
    assert response.context["workspace_summary"] == {"total": 1, "done": 0, "overdue": 1, "blocked": 0}


def test_gantt_omits_filtered_predecessors_and_lists_unscheduled_tasks(project_setup, client):
    actor, project = project_setup
    predecessor = task_for(actor, project, "Preparação")
    successor = task_for(actor, project, "Entrega programada", priority="HIGH")
    unscheduled = task_for(
        actor,
        project,
        "Sem programação",
        start_date=None,
        due_date=None,
        priority="HIGH",
        scheduling_mode="MANUAL",
    )
    save_dependency(actor=actor, predecessor=predecessor, successor=successor)
    client.force_login(actor)
    response = client.get(
        reverse("management:project-workspace", args=[project.pk, "gantt"]), {"priority": "HIGH"}
    )
    assert response.context["gantt_data"][0]["dependencies"] == []
    assert response.context["gantt_data"][0]["blocked_by_dependency"]
    assert len(response.context["dependencies"]) == 1
    assert [row["id"] for row in response.context["unscheduled_rows"]] == [str(unscheduled.pk)]


@pytest.mark.parametrize("as_json", [False, True])
def test_card_move_preserves_workspace_filters(project_setup, client, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Filtrada")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=Filtrada&priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    assert response.status_code == (200 if as_json else 302)
    assert (response.json()["url"] if as_json else without_analysis(response.url)) == reverse(
        "management:project-workspace", args=[project.pk, "kanban"]
    ) + "?q=Filtrada&priority=NORMAL"


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_rejected_card_move_keeps_board_context(project_setup, client, as_json, stale):
    actor, project = project_setup
    project.task_workflow["transitions"]["TODO"]["WAITING"] = "deny"
    project.save()
    task = task_for(actor, project, "Tarefa pendente")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=pendente",
        {"version": "" if stale else task.updated_at.isoformat(), "action": "wait"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    message = "O cartão mudou" if stale else "Esta transição não é permitida"
    if as_json:
        assert response.status_code == (409 if stale else 400)
        assert message in response.json()["error"]
        assert not list(get_messages(response.wsgi_request))
    else:
        assert response.status_code == 302
        assert without_analysis(response.url).endswith("/kanban/?q=pendente")
        assert message in without_analysis_html(client.get(without_analysis(response.url)).content.decode())
    task.refresh_from_db()
    assert task.status == "TODO"


@pytest.mark.parametrize("viewer", ["assignee", "project_manager", "manager", "member"])
def test_kanban_only_offers_authorized_actions(project_setup, client, user_factory, viewer):
    actor, project = project_setup
    task = task_for(actor, project, "Cartão protegido")
    if viewer == "project_manager":
        assignee = user_factory(role=actor.role_assignments.get().role)
        ProjectMember.objects.create(project=project, user=assignee, added_by=actor)
        task.assignee = assignee
        task.save()
        user = actor
    elif viewer == "assignee":
        user = actor
    else:
        role = actor.role_assignments.get().role if viewer == "manager" else Role.VIEWER
        user = user_factory(role=role)
        ProjectMember.objects.create(project=project, user=user, added_by=actor)
    client.force_login(user)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert ("data-card-handle" in html) == (viewer != "member")
    assert offered_transition(html, "IN_PROGRESS") == (viewer in {"assignee", "project_manager"})
    assert offered_transition(html, "CANCELLED") == (viewer != "member")
    assert not offered_transition(html, "TODO")
    assert offered_transition(html, "WAITING") == (viewer in {"assignee", "project_manager"})
    if viewer == "member":
        assert 'class="project-card-form"' not in html
    task.refresh_from_db()
    assert task.status == "TODO"


def test_kanban_manager_can_move_member_card_through_execution(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    task = task_for(actor, project, "Execução gerenciada")
    task.assignee = member
    task.save()
    client.force_login(actor)
    for action, status in [
        ("start", "IN_PROGRESS"),
        ("wait", "WAITING"),
        ("block", "BLOCKED"),
        ("start", "IN_PROGRESS"),
        ("done", "DONE"),
        ("reopen", "TODO"),
    ]:
        board = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
        assert offered_transition(without_analysis_html(board.content.decode()), status)
        response = client.post(
            reverse("management:project-card-move", args=[project.pk, task.pk]),
            {
                "version": task.updated_at.isoformat(),
                "action": action,
                "justification": "Atualização pelo gestor",
            },
            headers={"Accept": "application/json"},
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.status == status
        assert task.assignee_id == member.pk


@pytest.mark.parametrize(
    "permission,hidden_actions",
    [
        ("execute", {"start", "block", "done"}),
        ("delete", {"cancel"}),
    ],
)
def test_kanban_actions_respect_explicit_permissions(project_setup, client, permission, hidden_actions):
    actor, project = project_setup
    task_for(actor, project, "Permissões granulares")
    actor.role_assignments.get().role.capabilities.remove(
        Capability.objects.get(pk=f"management.tasks.{permission}")
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    for action in {"start", "block", "done", "cancel"}:
        from work.task_workflow import ACTIONS

        assert offered_transition(without_analysis_html(response.content.decode()), ACTIONS[action]) == (
            action not in hidden_actions
        )


@pytest.mark.parametrize("as_json", [False, True])
def test_kanban_denied_move_returns_to_board_with_reason(project_setup, client, user_factory, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Responsável exclusivo")
    manager = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=manager, added_by=actor)
    client.force_login(manager)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
        follow=True,
    )
    if as_json:
        assert response.status_code == 403
        assert (
            "Somente o responsável atual ou o gestor do projeto pode executar esta ação."
            in response.json()["error"]
        )
    else:
        assert response.status_code == 200
        assert [(without_analysis(url), status) for url, status in response.redirect_chain] == [
            (reverse("management:project-workspace", args=[project.pk, "kanban"]) + "?priority=NORMAL", 302)
        ]
        assert (
            "Somente o responsável atual ou o gestor do projeto pode executar esta ação."
            in without_analysis_html(response.content.decode())
        )
    task.refresh_from_db()
    assert task.status == "TODO"


def test_resource_forms_and_api_create(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    for kind in (
        "calendar",
        "cycles",
        "objectives",
        "key-results",
        "check-ins",
        "contributions",
        "charter",
        "stakeholders",
        "costs",
        "risks",
        "changes",
    ):
        assert (
            client.get(reverse("management:project-resource-create", args=[project.pk, kind])).status_code
            == 200
        )
        assert client.get(reverse("management:project-records", args=[project.pk, kind])).status_code == 200
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/cycles/",
        {
            "title": "API",
            "start_date": timezone.localdate().isoformat(),
            "end_date": (timezone.localdate() + timedelta(days=20)).isoformat(),
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["state"] == "DRAFT"
    response = client.post(
        reverse("management:project-resource-create", args=[project.pk, "cycles"]),
        {
            "title": "Formulário",
            "start_date": timezone.localdate().isoformat(),
            "end_date": (timezone.localdate() + timedelta(days=20)).isoformat(),
        },
    )
    assert response.status_code == 302, response.content


def test_card_version_and_permission_enforcement(project_setup, client, user_factory):
    actor, project = project_setup
    task = task_for(actor, project, "Cartão")
    version = task.updated_at.isoformat()
    move_card(actor=actor, task=task, version=version, action="start")
    with pytest.raises(ProjectConflict):
        move_card(actor=actor, task=task, version=version, action="done")
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": version, "action": "done"},
        content_type="application/json",
    )
    assert response.status_code == 409
    task.refresh_from_db()
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": task.updated_at.isoformat().replace("+00:00", "Z")},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    outsider = user_factory()
    client.force_login(outsider)
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/work/").status_code in {403, 404}


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_cycle_creation_serialized_postgresql(project_setup):
    if connection.vendor != "postgresql":
        pytest.skip("Exige PostgreSQL para validar travas concorrentes")
    actor, project = project_setup
    a, b = [task_for(actor, project, name) for name in "AB"]
    barrier = Barrier(2)

    def create(left, right):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            save_dependency(actor=actor, predecessor=left, successor=right)
            return "created"
        except ValidationError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create, a, b), pool.submit(create, b, a)]
        assert sorted(f.result(timeout=30) for f in futures) == ["created", "rejected"]
    assert TaskDependency.objects.count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_card_moves_and_database_evidence_protection(project_setup):
    if connection.vendor != "postgresql":
        pytest.skip("Exige PostgreSQL")
    from django.db import DatabaseError, transaction

    actor, project = project_setup
    task = task_for(actor, project, "Concorrência")
    version = task.updated_at.isoformat()
    barrier = Barrier(2)

    def move():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            move_card(actor=actor, task=task, version=version)
            return "moved"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(move), pool.submit(move)]
        assert sorted(f.result(timeout=30) for f in futures) == ["conflict", "moved"]
    baseline = create_baseline(actor=actor, project=project, title="Protegida", justification="Controle")
    with pytest.raises(DatabaseError), transaction.atomic():
        type(baseline).objects.filter(pk=baseline.pk).update(title="Adulterada")


def test_invalid_resource_forms_return_errors_and_scope_is_enforced(project_setup, client, user_factory):
    actor, project = project_setup
    client.force_login(actor)
    for kind in ("cycles", "objectives", "key-results", "check-ins", "contributions", "costs", "risks"):
        response = client.post(
            reverse("management:project-resource-create", args=[project.pk, kind]), {"title": "Incompleto"}
        )
        assert response.status_code == 200
        assert response.context["form"].errors
    other = user_factory()
    ProjectMember.objects.create(project=project, user=other, added_by=actor)
    client.force_login(other)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/calendar/",
        {"date": timezone.localdate().isoformat(), "working": False, "label": "Indevido"},
        content_type="application/json",
    )
    assert response.status_code == 403


def test_rollup_reopen_and_unrelated_updates_do_not_change_groups(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Pacote", structure_type="PACKAGE")
    child = task_for(actor, project, "Filha", parent=package)
    package.refresh_from_db()
    before = package.updated_at
    task_for(actor, project, "Independente")
    package.refresh_from_db()
    assert package.updated_at == before
    transition_task(actor=actor, task=child, action="done")
    transition_task(actor=actor, task=child, action="reopen", justification="Retrabalho")
    package.refresh_from_db()
    assert package.status == "TODO"
    update_task(
        actor=actor,
        task=package,
        title="Entrega revisada",
        start_date=package.start_date,
        due_date=package.due_date,
    )
    package.refresh_from_db()
    assert package.title == "Entrega revisada"
    with pytest.raises(ValidationError, match="calculadas"):
        update_task(actor=actor, task=package, due_date=package.due_date + timedelta(days=1))


def test_checkin_preserves_attachment_and_rejects_stale_removed_evidence(project_setup, settings, tmp_path):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from work.services import add_attachment, remove_attachment

    settings.MEDIA_ROOT = tmp_path
    actor, project = project_setup
    _, _, result = okr_for(actor, project)
    task = task_for(actor, project, "Evidências")
    attachment = add_attachment(
        actor=actor, task=task, upload=SimpleUploadedFile("pesquisa.txt", b"Pesquisa consolidada")
    )
    save_resource(
        actor=actor,
        project=project,
        kind="check-ins",
        values={"key_result": result, "value": 25, "comment": "Medição", "attachment": attachment},
    )
    with pytest.raises(ValidationError, match="preservado"):
        remove_attachment(actor=actor, attachment=attachment)
    attachment.refresh_from_db()
    assert attachment.available and attachment.file.storage.exists(attachment.file.name)
    other = create_project(
        actor=actor,
        code="EVIDENCE",
        title="Destino",
        description="Destino",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    with pytest.raises(ValidationError, match="evidência"):
        update_task(actor=actor, task=task, project=other, parent=other.tasks.get(title="Entrega principal"))
    removed = add_attachment(
        actor=actor, task=task, upload=SimpleUploadedFile("rascunho.txt", b"Rascunho descartado")
    )
    remove_attachment(actor=actor, attachment=removed)
    # The caller may have resolved a serializer relation before another request removed it.
    with pytest.raises(ValidationError, match="disponível"):
        save_resource(
            actor=actor,
            project=project,
            kind="check-ins",
            values={"key_result": result, "value": 50, "comment": "Medição", "attachment": removed},
        )


def test_invalid_schedule_token_renders_conflict(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    response = client.post(reverse("management:project-schedule", args=[project.pk]), {"token": "invalid"})
    assert response.status_code == 409
    assert "simulação" in without_analysis_html(response.content.decode())


def test_cancelled_empty_package_stays_cancelled_in_workspace(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Entrega cancelada", structure_type="PACKAGE")
    transition_task(actor=actor, task=package, action="cancel", justification="Escopo cancelado")
    row = next(row for row in workspace_data(project, actor)["tasks"] if row["id"] == str(package.pk))
    assert row["status"] == "CANCELLED"


def test_moving_task_refreshes_former_project_rollup(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Entrega", structure_type="PACKAGE")
    first = task_for(actor, project, "Primeira", parent=package)
    last = task_for(
        actor, project, "Última", parent=package, due_date=timezone.localdate() + timedelta(days=10)
    )
    other = create_project(
        actor=actor,
        code="MOVE",
        title="Destino",
        description="Destino",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    update_task(actor=actor, task=last, project=other, parent=other.tasks.get(title="Entrega principal"))
    package.refresh_from_db()
    assert package.due_date == first.due_date
    update_task(actor=actor, task=first, parent=project.tasks.get(title="Entrega principal"))
    package.refresh_from_db()
    assert package.start_date is None and package.due_date is None


def test_stale_objective_cannot_add_result_to_closed_cycle(project_setup):
    actor, project = project_setup
    cycle, objective, result = okr_for(actor, project)
    objective.refresh_from_db()
    assert objective.cycle.state == "ACTIVE"
    transition_cycle(actor=actor, cycle=cycle, action="close", justification="Concluído")
    with pytest.raises(ValidationError, match="encerrado"):
        save_resource(
            actor=actor,
            project=project,
            kind="key-results",
            justification="Ajuste",
            values={
                "objective": objective,
                "title": "Resultado indevido",
                "owner": actor,
                "unit_of_measure": result.unit_of_measure,
                "initial_value": Decimal(0),
                "target_value": Decimal(100),
                "direction": "INCREASE",
                "due_date": cycle.end_date,
            },
        )


def test_task_changes_preserve_delivery_cost_links(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Entrega com custo", structure_type="PACKAGE")
    save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": package, "description": "Serviço", "estimated": Decimal(100)},
    )
    with pytest.raises(ValidationError, match="custo"):
        update_task(
            actor=actor,
            task=package,
            structure_type="ACTIVITY",
            parent=project.tasks.get(title="Entrega principal"),
        )


def test_checkin_has_no_html_edit_endpoint(project_setup, client):
    actor, project = project_setup
    _, _, result = okr_for(actor, project)
    checkin = save_resource(
        actor=actor,
        project=project,
        kind="check-ins",
        values={"key_result": result, "value": 25, "comment": "Medição", "evidence_reference": "Relatório"},
    )
    client.force_login(actor)
    response = client.get(
        reverse("management:project-resource-edit", args=[project.pk, "check-ins", checkin.pk])
    )
    assert response.status_code == 404


def test_task_edit_form_uses_destination_project_parents(project_setup):
    from work.forms import TaskForm

    actor, project = project_setup
    task = task_for(actor, project, "Mover")
    other = create_project(
        actor=actor,
        code="DEST",
        title="Destino",
        description="Destino",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    parent = task_for(actor, other, "Entrega", structure_type="PACKAGE")
    form = TaskForm(
        actor=actor,
        instance=task,
        data={"project": str(other.pk), "parent": str(parent.pk)},
    )
    assert form.fields["parent"].queryset.filter(pk=parent.pk).exists()


def test_carry_rechecks_target_cycle_state(project_setup):
    actor, project = project_setup
    cycle, objective, _ = okr_for(actor, project)
    target = save_resource(
        actor=actor,
        project=project,
        kind="cycles",
        values={
            "title": "Próximo",
            "start_date": cycle.end_date + timedelta(days=1),
            "end_date": cycle.end_date + timedelta(days=30),
        },
    )
    carry_objective(actor=actor, objective=objective, target_cycle=target)
    transition_cycle(actor=actor, cycle=target, action="activate")
    with pytest.raises(ValidationError, match="rascunho"):
        carry_objective(actor=actor, objective=objective, target_cycle=target)


@pytest.mark.parametrize("transport", ["form", "api"])
def test_project_risk_create_and_edit_without_owner(project_setup, client, user_factory, transport):
    from work.models import ProjectRisk

    actor, project = project_setup
    other = user_factory()
    client.force_login(actor)
    values = {"title": "Atraso na entrega", "assessment": "Probabilidade alta", "response": "Replanejar"}
    if transport == "form":
        values.update(probability=4, impact=5, status="OPEN")
        url = reverse("management:project-resource-create", args=[project.pk, "risks"])
        page = client.get(url)
        form = page.context["form"]
        assert "owner" not in form.fields
        assert "adjustment_reason" not in form.fields
        assert "ui-input" in form.fields["assessment"].widget.attrs["class"]
        assert "ui-select" in form.fields["institutional_risk"].widget.attrs["class"]
        assert "GESTÃO &gt; Riscos" in without_analysis_html(page.content.decode())
        assert client.post(url, {}).context["form"].errors
        response = client.post(url, values)
        assert response.status_code == 302
    else:
        url = f"/api/v1/portfolio/projects/{project.pk}/risks/"
        response = client.post(url, values, content_type="application/json")
        assert response.status_code == 201, response.content
        assert response.json()["owner"] == actor.pk
    risk = ProjectRisk.objects.get(project=project)
    assert risk.owner == actor
    assert risk.exposure == (20 if transport == "form" else 9)
    values.update(title="Atraso revisado", owner=other.pk)
    if transport == "form":
        response = client.post(
            reverse("management:project-resource-edit", args=[project.pk, "risks", risk.pk]), values
        )
        assert response.status_code == 302
    else:
        response = client.patch(f"{url}{risk.pk}/", values, content_type="application/json")
        assert response.status_code == 200, response.content
        assert response.json()["owner"] == actor.pk
    risk.refresh_from_db()
    assert risk.title == "Atraso revisado"
    assert risk.owner_id == actor.pk


@pytest.mark.parametrize(
    "approach,role",
    [
        ("TRADITIONAL", "PROJECT_MANAGER"),
        ("SCRUM", "SCRUM_MASTER"),
        ("SCRUM", "TECHNICAL_LEAD"),
    ],
)
def test_project_risk_follows_current_manager(project_setup, user_factory, approach, role):
    from work.models import ProjectRisk
    from work.project_serializers import RECORD_SERIALIZERS

    actor, project = project_setup
    replacement = user_factory(role="ADMIN")
    product_manager = user_factory(role="ADMIN")
    project.approach, project.manager_role = approach, role
    from tests.support.planning_helpers import link_project_product

    link_project_product(project, product_manager)
    project.save()
    risk = save_resource(
        actor=actor,
        project=project,
        kind="risks",
        values={
            "title": "Atraso",
            "assessment": "Alta",
            "response": "Mitigar",
            "owner": product_manager,
        },
    )
    assert risk.owner == actor
    project.manager = replacement
    project.save()
    risk = ProjectRisk.objects.get(pk=risk.pk)
    assert risk.owner == replacement
    assert RECORD_SERIALIZERS["risks"](risk).data["owner"] == replacement.pk


def test_project_risk_institutional_reference_permissions(project_setup, unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from tests.support.risk_governance import create_risk
    from work.project_forms import record_form

    actor, project = project_setup
    institutional = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    values = {
        "title": "Atraso",
        "assessment": "Alta",
        "response": "Mitigar",
        "institutional_risk": institutional,
    }
    governance_assignment = RoleAssignment.objects.create(
        user=actor,
        role=Role.GOVERNANCE_MANAGER,
    )
    risk = save_resource(actor=actor, project=project, kind="risks", values=values)
    assert risk.institutional_risk == institutional
    governance_assignment.delete()
    restricted = actor
    form = record_form("risks", actor=restricted, project=project)
    assert institutional not in form.fields["institutional_risk"].queryset
    with pytest.raises(PermissionDenied, match="Referência organizacional"):
        save_resource(actor=restricted, project=project, kind="risks", values=values)


@pytest.mark.parametrize("approach", ["TRADITIONAL", "SCRUM"])
def test_scope_separates_deliverables_from_schedule(project_setup, client, approach):
    actor, project = project_setup
    project.approach = approach
    project.manager_role = "SCRUM_MASTER" if approach == "SCRUM" else "PROJECT_MANAGER"
    project.save(update_fields=["approach", "manager_role"])
    delivery = update_task(
        actor=actor, task=project.tasks.get(title="Entrega principal"), title="Sistema implantado"
    )
    package = task_for(actor, project, "Ambiente homologado", structure_type="PACKAGE", parent=delivery)
    activity = task_for(actor, project, "Configurar ambiente", parent=package)
    child = task_for(actor, project, "Configurar acesso", parent=activity)
    milestone = task_for(
        actor,
        project,
        "Homologação concluída",
        structure_type="MILESTONE",
        parent=package,
        due_date=timezone.localdate(),
    )
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "work"])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["scope_rows"] == []
    scope = client.get(reverse("management:project-workspace", args=[project.pk, "management"])).context[
        "scope_rows"
    ]
    execution = response.context["execution_rows"]
    assert [(row["id"], row["structure_label"]) for row in scope] == [
        (str(delivery.pk), "Entrega/Fase"),
        (str(package.pk), "Pacote de trabalho"),
    ]
    by_id = {row["id"]: row for row in execution}
    assert set(by_id) == {str(activity.pk), str(child.pk), str(milestone.pk)}
    assert by_id[str(activity.pk)]["structure_label"] == "Tarefa"
    assert by_id[str(activity.pk)]["ancestors"] == ""
    assert by_id[str(activity.pk)]["depth"] == 0
    assert by_id[str(activity.pk)]["parent_title"] == package.title
    assert by_id[str(child.pk)]["structure_label"] == "Subtarefa"
    assert by_id[str(child.pk)]["ancestors"] == str(activity.pk)
    assert by_id[str(child.pk)]["depth"] == 1
    assert by_id[str(milestone.pk)]["structure_label"] == "Marco"
    html = without_analysis_html(response.content.decode())
    assert 'aria-label="Estrutura Analítica do Projeto"' not in html
    assert activity.title in html and milestone.title in html
    eap_url = reverse("management:project-workspace", args=[project.pk, "management"])
    assert ">EAP</a>" not in html
    response = client.get(eap_url)
    assert response.status_code == 200
    eap_html = without_analysis_html(response.content.decode())
    assert 'aria-current="page" href="' + eap_url + '">Gestão</a>' in eap_html
    assert 'aria-label="Tarefas e marcos"' not in eap_html
    eap = eap_html.split('aria-label="Estrutura Analítica do Projeto"')[1].split("</section>")[0]
    assert delivery.title in eap and package.title in eap
    assert activity.title not in eap and milestone.title not in eap
    edit_url = reverse("management:task-edit", args=[package.pk])
    assert edit_url in eap
    overview = client.get(reverse("management:project-detail", args=[project.pk]))
    assert overview.status_code == 200
    overview_html = without_analysis_html(overview.content.decode())
    readonly_eap = overview_html.split('aria-label="Estrutura Analítica do Projeto"')[1].split("</section>")[
        0
    ]
    assert delivery.title in readonly_eap and package.title in readonly_eap
    assert activity.title not in readonly_eap and milestone.title not in readonly_eap
    assert "<a " not in readonly_eap and "<form" not in readonly_eap
    assert "project-scope-actions" not in readonly_eap
    assert "<h2>Tarefas</h2>" not in overview_html
    gantt_url = reverse("management:project-workspace", args=[project.pk, "gantt"])
    assert f'href="{gantt_url}">Gantt</a>' in html
    # Filtering a delivery includes its entire decomposition, without changing its classification.
    response = client.get(url, {"delivery": str(delivery.pk)})
    assert response.context["scope_rows"] == []
    assert len(response.context["execution_rows"]) == 3
    response = client.get(url, {"q": delivery.title})
    assert response.context["scope_rows"] == []
    assert response.context["execution_rows"] == []


def test_scope_row_marks_delivery_by_structure_role_in_pt_and_en(project_setup, client):
    from core.models import UserIdentity

    actor, project = project_setup
    delivery = project.tasks.get(title="Entrega principal")
    task_for(actor, project, "Pacote de apoio", structure_type="PACKAGE")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "management"])
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row

    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row
    assert "Delivery/Phase" in delivery_row


def test_optional_package_costs_can_be_created_edited_and_viewed_from_scope(project_setup, client):
    actor, project = project_setup
    package = task_for(actor, project, "Pacote com orçamento", structure_type="PACKAGE")
    empty = task_for(actor, project, "Pacote sem orçamento", structure_type="PACKAGE")
    client.force_login(actor)
    workspace_url = reverse("management:project-workspace", args=[project.pk, "management"])
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    response = client.get(workspace_url)
    assert "Sem custos cadastrados" in without_analysis_html(response.content.decode())
    assert f"{create_url}?delivery={package.pk}" in without_analysis_html(response.content.decode())
    form = client.get(create_url, {"delivery": package.pk}).context["form"]
    assert form["delivery"].value() == package.pk
    assert "adjustment_reason" not in form.fields
    values = {"delivery": str(package.pk), "description": "Licenças", "estimated": "1200,50", "actual": "0"}
    response = client.post(create_url, values)
    assert response.status_code == 302
    assert without_analysis(response.url) == f"{list_url}?delivery={package.pk}"
    cost = package.costs.get()
    edit_url = reverse("management:project-resource-edit", args=[project.pk, "costs", cost.pk])
    assert client.post(edit_url, {**values, "actual": "350,25"}).status_code == 302
    assert (
        client.post(
            create_url, {**values, "description": "Suporte", "estimated": "200", "actual": "50"}
        ).status_code
        == 302
    )
    response = client.get(workspace_url)
    rows = {row["id"]: row for row in response.context["scope_rows"]}
    assert rows[str(package.pk)]["costs"]["estimated"] == Decimal("1400.50")
    assert rows[str(package.pk)]["costs"]["actual"] == Decimal("400.25")
    assert rows[str(empty.pk)]["costs"] is None
    assert not empty.costs.exists()
    response = client.get(list_url, {"delivery": empty.pk})
    assert response.context["records"] == []
    assert client.get(list_url, {"delivery": package.pk}).context["records"]
    response = client.post(create_url, {**values, "estimated": "-1"})
    assert "estimated" in response.context["form"].errors
    assert package.costs.count() == 2


def test_cost_package_selection_rejects_invalid_activity_and_foreign_project(project_setup, client):
    actor, project = project_setup
    activity = task_for(actor, project, "Tarefa")
    other = create_project(
        actor=actor,
        code="OTHER-COST",
        title="Outro projeto",
        description="Projeto para validar o isolamento dos custos.",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    foreign = task_for(actor, other, "Pacote de outro projeto", structure_type="PACKAGE")
    client.force_login(actor)
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    for invalid in ("invalid", str(activity.pk), str(foreign.pk)):
        assert client.get(create_url, {"delivery": invalid}).status_code == 404
        assert client.get(list_url, {"delivery": invalid}).status_code == 404
    for invalid in (activity, foreign):
        response = client.post(
            create_url,
            {
                "delivery": str(invalid.pk),
                "description": "Inválido",
                "estimated": "100",
                "actual": "0",
            },
        )
        assert "delivery" in response.context["form"].errors
    assert not project.costs.exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_partial_and_direct_page(project_setup, client, view):
    actor, project = project_setup
    task = task_for(actor, project, "Detalhes no workspace")
    client.force_login(actor)
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert direct.status_code == partial.status_code == 200
    assert b"management-shell" in direct.content
    assert b"data-project-task-content" not in direct.content
    assert b"management-shell" not in partial.content
    assert b"data-project-task-content" in partial.content
    assert "X-Project-Dialog" in partial.headers["Vary"]


def test_task_dialog_edit_validation_and_save(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Antes da edição")
    client.force_login(actor)
    url = reverse("management:task-edit", args=[task.pk])
    response = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    form = response.context["form"]
    values = {field.name: field.value() if field.value() is not None else "" for field in form}
    values["title"] = ""
    invalid = client.post(url, values, HTTP_X_PROJECT_DIALOG="1")
    assert invalid.status_code == 200
    assert b"data-form-invalid" in invalid.content
    task.refresh_from_db()
    assert task.title == "Antes da edição"
    values["title"] = "Depois da edição"
    saved = client.post(url, values, HTTP_X_PROJECT_DIALOG="1", follow=True)
    assert saved.status_code == 200
    assert b"data-project-task-content" in saved.content
    assert b"data-form-invalid" not in saved.content
    task.refresh_from_db()
    assert task.title == values["title"]


def test_task_dialog_actions_return_partial_errors(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Ação no diálogo")
    client.force_login(actor)
    invalid = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": ""},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in invalid.content
    assert b"ui-alert-danger" in invalid.content
    saved = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": "Comentário no workspace"},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in saved.content
    assert task.comments.filter(body="Comentário no workspace").exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_keeps_access_checks(project_setup, client, user_factory, view):
    actor, project = project_setup
    task = task_for(actor, project, "Tarefa restrita")
    client.force_login(user_factory())
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert partial.status_code == direct.status_code
    assert partial.status_code in {403, 404}
    assert b"data-project-task-content" not in partial.content


def test_cancelled_project_is_read_only_and_closes_pending_work(project_setup, user_factory):
    from work.services import add_project_member, update_project

    actor, project = project_setup
    package = task_for(actor, project, "Entrega vazia", structure_type="PACKAGE")
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Ampliar escopo",
            "justification": "Necessidade",
            "scope_impact": "Médio",
            "schedule_impact": "Nenhum",
            "cost_impact": "Nenhum",
            "proposed_scope": "Escopo ampliado",
        },
    )
    project = transition_project(
        actor=actor, project=project, target_status="CANCELLED", justification="Sem verba"
    )
    change.refresh_from_db()
    package.refresh_from_db()
    assert change.state == "REJECTED"
    assert package.status == "CANCELLED"
    assert package.activities.filter(event_type="STATUS_CHANGED").exists()
    with pytest.raises(ValidationError, match="consulta"):
        update_project(actor=actor, project=project, title="Outro")
    with pytest.raises(ValidationError, match="consulta"):
        add_project_member(actor=actor, project=project, user=user_factory(role=None), unit=project.unit)


def test_closed_linked_project_is_an_anchor_and_can_be_unlinked(project_setup):
    actor, project = project_setup
    other = create_project(
        actor=actor,
        code="ANCORA",
        title="Projeto encerrado",
        description="Projeto encerrado",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    a = task_for(actor, other, "Predecessora")
    b = task_for(actor, project, "Sucessora")
    dependency = save_dependency(actor=actor, predecessor=a, successor=b)
    transition_task(actor=actor, task=a, action="cancel", justification="Fora de escopo")
    transition_project(actor=actor, project=other, target_status="CANCELLED", justification="Encerrado")
    assert simulate_schedule(actor=actor, project=project, changes={})["conflicts"] == []
    save_dependency(
        actor=actor,
        predecessor=a,
        successor=b,
        instance=dependency,
        remove=True,
        justification="Projeto de origem encerrado",
    )
    assert not TaskDependency.objects.filter(pk=dependency.pk).exists()


def test_project_risks_list_by_exposure_with_their_owner(project_setup, client):
    from work.models import ProjectRisk

    actor, project = project_setup
    low = ProjectRisk.objects.create(project=project, title="Low", probability=1, impact=2, response="Watch")
    high = ProjectRisk.objects.create(project=project, title="High", probability=5, impact=4, response="Act")
    closed = ProjectRisk.objects.create(
        project=project, title="Closed", probability=5, impact=5, response="Done", status="CLOSED"
    )
    client.force_login(actor)
    page = client.get(reverse("management:project-records", args=[project.pk, "risks"]))
    assert [obj for obj, _values in page.context["records"]] == [high, low, closed]
    values = dict(page.context["records"][0][1])
    assert 20 in values.values()
    assert high.owner == project.manager


def test_project_risk_owner_must_be_an_active_member(project_setup, client, user_factory):
    actor, project = project_setup
    outsider = user_factory()
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/risks/",
        {"title": "x", "response": "y", "risk_owner": outsider.pk},
        content_type="application/json",
    )
    assert response.status_code == 400


def test_active_project_baseline_changes_only_through_a_decided_request(project_setup, user_factory):
    from work.models import ProjectMember
    from work.project_services import decide_change, save_resource
    from work.services import update_project

    actor, project = project_setup
    assert project.status == "ACTIVE"
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, planned_end=project.planned_end + timedelta(days=30))
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "N", "scope": "Initial", "sponsor": "Board", "success_criteria": "OK"},
    )
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor, project=project, kind="charter", instance=charter, values={"scope": "Wider"}
        )

    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    change = save_resource(
        actor=member,
        project=project,
        kind="changes",
        values={
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    with pytest.raises(PermissionDenied):
        decide_change(actor=member, change=change, approve=True, justification="Self")
    decide_change(actor=actor, change=change, approve=True, justification="Agreed")
    charter.refresh_from_db()
    assert charter.scope == "Wider"


def _change_request(actor, project, **values):
    return save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Move the finish",
            "justification": "Demand",
            "scope_impact": "None",
            "schedule_impact": "Later",
            "cost_impact": "None",
            **values,
        },
    )


def test_portfolio_approver_applies_a_date_change(project_setup, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=["portfolio.projects.read", "portfolio.projects.approve", "management.tasks.read"]
        )
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    # A team member who approves, but doesn't manage the project; the schedule preview needs task access.
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    target = project.planned_end + timedelta(days=30)
    change = _change_request(actor, project, planned_end=target)
    decide_change(actor=approver, change=change, approve=True, justification="Agreed")
    project.refresh_from_db()
    assert project.planned_end == target


def test_schedule_simulation_cannot_move_an_active_project_dates(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Atividade")
    with pytest.raises(ValidationError):
        simulate_schedule(
            actor=actor,
            project=project,
            changes={str(task.pk): {"start": task.start_date, "end": task.due_date}},
            project_dates={
                str(project.pk): {
                    "start": project.planned_start,
                    "end": project.planned_end + timedelta(days=9),
                }
            },
        )


def test_members_request_changes_and_only_deciders_see_decision_buttons(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    client.force_login(member)
    records = reverse("management:project-records", args=[project.pk, "changes"])
    create = reverse("management:project-resource-create", args=[project.pk, "changes"])
    assert create in client.get(records).content.decode()
    response = client.post(
        create,
        {
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    assert response.status_code == 302
    assert 'value="approve"' not in client.get(records).content.decode()
    client.force_login(actor)
    assert 'value="approve"' in client.get(records).content.decode()
    _change_request(actor, project, proposed_scope="Narrower")
    assert client.get(records).content.decode().count('value="approve"') == 1


def test_approver_without_schedule_access_gets_a_message_not_a_403(project_setup, client, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    # A dependency on another team's project the approver doesn't manage or see.
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Outro",
        description="Outro",
        manager=user_factory(),
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    save_dependency(
        actor=actor,
        predecessor=task_for(actor, other, "Segredo"),
        successor=task_for(actor, project, "Atividade"),
    )
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.approve"])
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    change = _change_request(actor, project, planned_end=project.planned_end + timedelta(days=30))
    client.force_login(approver)
    response = client.post(
        reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
        {"action": "approve", "justification": "Agreed"},
    )
    assert response.status_code == 302
    assert [m.level_tag for m in get_messages(response.wsgi_request)] == ["error"]
    change.refresh_from_db()
    assert change.state == "PENDING"
