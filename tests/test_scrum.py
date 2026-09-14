from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse

from tests.test_project_workspace import project_setup, task_for  # noqa: F401
from work.models import BacklogItem, ProjectMember, Sprint, SprintItem
from work.project_services import ProjectConflict
from work.scrum_services import save_scrum, scrum_action, scrum_data
from work.services import transition_task, update_project, update_task

pytestmark = pytest.mark.django_db


@pytest.fixture
def scrum_setup(project_setup):  # noqa: F811
    actor, project = project_setup
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    return actor, project


def item_for(actor, project, title="Demanda"):
    return save_scrum(actor=actor, project=project, kind="backlog", values={"title": title})


def sprint_for(actor, project, title="Sprint 1", **values):
    return save_scrum(
        actor=actor,
        project=project,
        kind="sprints",
        values={
            "title": title,
            "goal": "Entregar valor",
            "start_date": project.planned_start,
            "end_date": project.planned_end,
            **values,
        },
    )


def act(actor, project, operation, **values):
    return scrum_action(actor=actor, project=project, operation=operation, **values)


def test_optional_activation_and_history(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    sprint = sprint_for(actor, project)
    act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError, match="Sprint ativa"):
        update_project(actor=actor, project=project, scrum_enabled=False)
    act(actor, project, "cancel", sprint=sprint.pk, justification="Replanejamento")
    project = update_project(actor=actor, project=project, scrum_enabled=False)
    assert project.scrum_visible
    with pytest.raises(ValidationError, match="Habilite"):
        act(actor, project, "archive", item=item.pk)
    project = update_project(
        actor=actor, project=project, approach="TRADITIONAL", okr_enabled=True, manager_role="PROJECT_MANAGER"
    )
    assert scrum_data(project, actor)["backlog"][0]["title"] == item.title
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, scrum_enabled=True)
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    act(actor, project, "archive", item=item.pk)
    act(actor, project, "reopen", item=item.pk)
    assert BacklogItem.objects.get(pk=item.pk).state == "PENDING"


def test_approach_requires_separate_deactivation(scrum_setup):
    actor, project = scrum_setup
    with pytest.raises(ValidationError, match="Desative"):
        update_project(
            actor=actor,
            project=project,
            approach="TRADITIONAL",
            okr_enabled=True,
            manager_role="PROJECT_MANAGER",
            scrum_enabled=False,
        )


def test_sprint_lifecycle_and_snapshots(scrum_setup):
    actor, project = scrum_setup
    first, second = item_for(actor, project, "Primeiro"), item_for(actor, project, "Segundo")
    sprint = sprint_for(actor, project)
    for item in [first, second]:
        act(actor, project, "allocate", sprint=sprint.pk, item=item.pk)
    act(actor, project, "start", sprint=sprint.pk)
    act(actor, project, "complete", item=first.pk)
    act(actor, project, "close", sprint=sprint.pk)
    entries = list(sprint.items.order_by("position"))
    assert [e.result["outcome"] for e in entries] == ["DONE", "RETURNED"]
    assert not sprint.items.filter(allocated=True).exists()
    assert list(project.backlog_items.values_list("pk", flat=True)) == [first.pk, second.pk]
    act(actor, project, "reopen", item=first.pk)
    save_scrum(actor=actor, project=project, kind="backlog", pk=first.pk, values={"title": "Mudou"})
    entries[0].refresh_from_db()
    assert entries[0].result["title"] == "Primeiro"
    assert entries[0].result["state"] == "DONE"
    with pytest.raises(ValidationError):
        act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError):
        save_scrum(actor=actor, project=project, kind="sprints", pk=sprint.pk, values={"title": "Mudou"})
    another = sprint_for(actor, project, "Sprint 2")
    act(actor, project, "allocate", sprint=another.pk, item=second.pk)
    assert project.activities.filter(event_type="SCRUM_ACTION").exists()


def test_task_link_and_explicit_completion(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    other = item_for(actor, project, "Outra")
    task = task_for(actor, project, "Executar")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    act(actor, project, "link_task", item=other.pk, task=task.pk)
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    with pytest.raises(ValidationError, match="tarefas abertas"):
        act(actor, project, "complete", item=item.pk)
    with pytest.raises(ValidationError, match="mesmo projeto"):
        update_task(actor=actor, task=task, project=None)
    task = transition_task(actor=actor, task=task, action="start")
    task = transition_task(actor=actor, task=task, action="done")
    item.refresh_from_db()
    assert item.state == "PENDING"
    act(actor, project, "complete", item=item.pk)
    act(actor, project, "reopen", item=item.pk)
    destination = project.tasks.get(title="Entrega principal")
    act(actor, project, "unlink_task", item=item.pk, task=task.pk, destination_parent=destination.pk)
    task.refresh_from_db()
    assert task.parent_id == destination.pk


def test_cancelled_tasks_not_automatic_completion(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Cancelada")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    transition_task(actor=actor, task=task, action="cancel", justification="Não necessária")
    item.refresh_from_db()
    assert item.state == "PENDING"


def test_validation_and_ordering(scrum_setup):
    actor, project = scrum_setup
    a, b = item_for(actor, project, "A"), item_for(actor, project, "B")
    act(actor, project, "order_backlog", item=b.pk, direction="up")
    assert list(project.backlog_items.values_list("pk", flat=True)) == [b.pk, a.pk]
    s, other = sprint_for(actor, project), sprint_for(actor, project, "Outra")
    act(actor, project, "allocate", sprint=s.pk, item=a.pk)
    with pytest.raises(ProjectConflict):
        act(actor, project, "allocate", sprint=other.pk, item=a.pk)
    act(actor, project, "allocate", sprint=s.pk, item=b.pk)
    act(actor, project, "order_sprint", sprint=s.pk, item=b.pk, direction="up")
    assert list(s.items.values_list("item_id", flat=True)) == [b.pk, a.pk]
    act(actor, project, "start", sprint=s.pk)
    with pytest.raises(ProjectConflict):
        act(actor, project, "start", sprint=other.pk)
    with pytest.raises(ValidationError):
        act(actor, project, "cancel", sprint=s.pk)
    with pytest.raises(ValidationError):
        act(actor, project, "archive", item=a.pk)
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, planned_end=project.planned_start)
    with pytest.raises(ValidationError):
        sprint_for(
            actor, project, end_date=project.planned_start.replace(year=project.planned_start.year - 1)
        )
    empty = sprint_for(actor, project, goal="")
    with pytest.raises(ValidationError, match="objetivo"):
        act(actor, project, "start", sprint=empty.pk)


def test_permissions_and_restricted_tasks(scrum_setup, user_factory, client):
    actor, project = scrum_setup
    viewer = user_factory(role=actor.role_assignments.first().role)
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    item = item_for(actor, project)
    task = task_for(actor, project, "Restrita")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    assert scrum_data(project, viewer)["backlog"][0]["id"] == str(item.pk)
    with pytest.raises(PermissionDenied):
        act(viewer, project, "archive", item=item.pk)
    outsider = user_factory(role=actor.role_assignments.first().role)
    with pytest.raises(PermissionDenied):
        scrum_data(project, outsider)
    # Source policy can restrict a task even for a project manager.
    task.refresh_from_db()
    task.assignee = viewer
    task.source_managed = True
    task.source_type = "unavailable.source"
    task.save()
    assert scrum_data(project, actor)["backlog"][0]["tasks"] == []
    client.force_login(actor)
    response = client.get(reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk]))
    assert response.status_code == 200
    assert "Restrita" not in response.content.decode()


def test_api_and_html(scrum_setup, client):
    actor, project = scrum_setup
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.post(base + "scrum/backlog/", {"title": "API"}, content_type="application/json")
    assert response.status_code == 201, response.content
    item_id = response.json()["id"]
    response = client.patch(
        base + f"scrum/backlog/{item_id}/", {"description": "Editado"}, content_type="application/json"
    )
    assert response.status_code == 200
    response = client.post(
        base + "scrum/actions/", {"operation": "archive", "item": item_id}, content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json()["backlog"][0]["state"] == "ARCHIVED"
    assert client.delete(base + f"scrum/backlog/{item_id}/").status_code == 405
    assert client.get(base + "scrum/backlog/" + "-" * 36 + "/").status_code == 400
    for tab in ["backlog", "sprints"]:
        assert client.get(reverse("management:project-workspace", args=[project.pk, tab])).status_code == 200
        assert (
            client.get(reverse("management:project-scrum-create", args=[project.pk, tab])).status_code == 200
        )
    sprint = sprint_for(actor, project)
    assert (
        client.get(
            reverse("management:project-scrum-detail", args=[project.pk, "sprints", sprint.pk])
        ).status_code
        == 200
    )
    update_project(actor=actor, project=project, scrum_enabled=False)
    response = client.post(base + "scrum/backlog/", {"title": "Bloqueado"}, content_type="application/json")
    assert response.status_code == 400
    response = client.get(reverse("management:project-workspace", args=[project.pk, "backlog"]))
    assert "somente para consulta" in response.content.decode()
    assert "Criar entrega" not in response.content.decode()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["start", "allocate"])
def test_concurrent_sprints(scrum_setup, operation):
    if connection.vendor != "postgresql":
        pytest.skip("Bloqueio concorrente exige PostgreSQL")
    actor, project = scrum_setup
    a, b = sprint_for(actor, project), sprint_for(actor, project, "Outra")
    item = item_for(actor, project)
    barrier = Barrier(2)

    def execute(sprint):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            act(
                actor,
                project,
                operation,
                sprint=sprint.pk,
                **({"item": item.pk} if operation == "allocate" else {}),
            )
            return "ok"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, [a, b]))
    assert sorted(results) == ["conflict", "ok"]
    if operation == "start":
        assert Sprint.objects.filter(project=project, state="ACTIVE").count() == 1
    else:
        assert SprintItem.objects.filter(item=item, allocated=True).count() == 1


def test_existing_projects_default_and_api_activation(project_setup, client):  # noqa: F811
    actor, project = project_setup
    assert not project.scrum_enabled
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk])
    assert client.patch(url, {"scrum_enabled": True}, content_type="application/json").status_code == 400
    assert (
        client.get(reverse("management:project-workspace", args=[project.pk, "backlog"])).status_code == 404
    )
    response = client.patch(
        url,
        {"approach": "SCRUM", "manager_role": "TECHNICAL_LEAD", "scrum_enabled": True},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["scrum_enabled"] is True


def test_remove_and_reallocate_preserve_order(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    sprint = sprint_for(actor, project)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    act(actor, project, "remove", item=item.pk, sprint=sprint.pk)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    assert sprint.items.filter(allocated=True).count() == 1
    assert sprint.items.get().result == {}


def test_cross_project_links_rejected(scrum_setup):
    from django.http import Http404

    from work.services import create_project

    actor, project = scrum_setup
    item = item_for(actor, project)
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Outro projeto",
        description="Outro projeto",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    task = task_for(actor, other, "Tarefa de outro projeto")
    with pytest.raises(Http404):
        act(actor, project, "link_task", item=item.pk, task=task.pk)
    task.refresh_from_db()
    assert task.parent.project_id == other.pk


def test_disabled_task_module_blocks_link_actions(scrum_setup, client):
    from core.models import ModuleConfiguration

    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Tarefa")
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    payload = {"operation": "link_task", "item": str(item.pk), "task": str(task.pk)}
    assert (
        client.post(
            reverse("project-detail", args=[project.pk]) + "scrum/actions/",
            payload,
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(reverse("management:project-scrum-action", args=[project.pk]), payload).status_code == 403
    )
    body = client.get(
        reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk])
    ).content.decode()
    assert "Mover tarefa existente para esta entrega" not in body


def test_closed_sprint_api_reads_and_rejects_edits(scrum_setup, client):
    actor, project = scrum_setup
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.post(
        base + "scrum/sprints/",
        {
            "title": "API Sprint",
            "goal": "Objetivo",
            "start_date": project.planned_start.isoformat(),
            "end_date": project.planned_end.isoformat(),
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    sprint = response.json()["id"]
    assert client.get(base + f"scrum/sprints/{sprint}/").status_code == 200
    for operation in ["start", "close"]:
        response = client.post(
            base + "scrum/actions/",
            {"operation": operation, "sprint": sprint},
            content_type="application/json",
        )
        assert response.status_code == 200
    assert (
        client.patch(
            base + f"scrum/sprints/{sprint}/", {"title": "Alteração"}, content_type="application/json"
        ).status_code
        == 400
    )


def test_project_cannot_end_with_active_sprint(scrum_setup):
    from work.services import transition_project

    actor, project = scrum_setup
    sprint = sprint_for(actor, project)
    act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError, match="Sprint ativa"):
        transition_project(actor=actor, project=project, target_status="COMPLETED")
    act(actor, project, "close", sprint=sprint.pk)
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    with pytest.raises(ValidationError, match="somente consulta"):
        item_for(actor, project)


def test_delivery_identity_and_refinement(scrum_setup, client):
    from work.models import Task
    from work.services import create_task

    actor, project = scrum_setup
    item = item_for(actor, project, "Entrega única")
    assert item.delivery.structure_type == "PACKAGE"
    assert item.delivery.project_id == project.pk
    assert Task.objects.filter(project=project, title=item.title).count() == 1
    task = create_task(actor=actor, project=project, title="Refinar", assignee=actor, parent=item.delivery)
    subtask = create_task(actor=actor, project=project, title="Detalhar", assignee=actor, parent=task)
    assert set(item.tasks.values_list("pk", flat=True)) == {task.pk, subtask.pk}
    update_task(actor=actor, task=item.delivery, title="Resultado esperado")
    item.refresh_from_db()
    assert item.title == "Resultado esperado"
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk]) + f"scrum/backlog/{item.pk}/"
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["delivery_id"] == str(item.delivery_id)
    assert response.json()["title"] == "Resultado esperado"
    response = client.get(reverse("management:project-workspace", args=[project.pk, "backlog"]))
    assert "Resultado esperado" in response.content.decode()
    assert "Refinar" not in response.content.decode()


def test_add_existing_delivery_and_reject_invalid_identity(scrum_setup):
    actor, project = scrum_setup
    delivery = task_for(actor, project, "Existente", structure_type="PACKAGE")
    item = save_scrum(actor=actor, project=project, kind="backlog", values={"delivery_id": delivery.pk})
    assert item.delivery_id == delivery.pk
    with pytest.raises(ProjectConflict, match="já pertence"):
        save_scrum(actor=actor, project=project, kind="backlog", values={"delivery_id": delivery.pk})
    with pytest.raises(ValidationError, match="permanecer"):
        update_task(
            actor=actor,
            task=delivery,
            structure_type="ACTIVITY",
            parent=project.tasks.get(title="Entrega principal"),
        )
    with pytest.raises(ValidationError):
        save_scrum(
            actor=actor,
            project=project,
            kind="backlog",
            values={"delivery_id": delivery.pk, "title": "Duplicada"},
        )


def test_acceptance_guards_descendants_and_content(scrum_setup):
    from work.services import create_task

    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Executar", parent=item.delivery)
    transition_task(actor=actor, task=task, action="start")
    transition_task(actor=actor, task=task, action="done")
    item.refresh_from_db()
    assert item.delivery.status == "DONE"
    assert item.state == "PENDING"
    update_task(actor=actor, task=item.delivery, description="Pronto para aceite")
    act(actor, project, "complete", item=item.pk)
    with pytest.raises(ValidationError, match="Reabra"):
        transition_task(actor=actor, task=task, action="reopen", justification="Novo trabalho")
    with pytest.raises(ValidationError, match="Reabra"):
        create_task(actor=actor, project=project, title="Novo trabalho", assignee=actor, parent=item.delivery)
    with pytest.raises(ValidationError, match="Reabra"):
        update_task(actor=actor, task=item.delivery, title="Alteração após aceite")
    act(actor, project, "reopen", item=item.pk)
    new = create_task(
        actor=actor, project=project, title="Novo trabalho", assignee=actor, parent=item.delivery
    )
    assert item.tasks.filter(pk=new.pk).exists()
    with pytest.raises(ValidationError, match="tarefas abertas"):
        act(actor, project, "complete", item=item.pk)


@pytest.mark.parametrize("parent_first", [True, False])
def test_overlapping_sprint_allocations_rejected(scrum_setup, parent_first):
    actor, project = scrum_setup
    parent = item_for(actor, project, "Entrega maior")
    child = item_for(actor, project, "Entrega menor")
    update_task(actor=actor, task=child.delivery, parent=parent.delivery)
    first, second = (parent, child) if parent_first else (child, parent)
    sprint = sprint_for(actor, project)
    other = sprint_for(actor, project, "Outra")
    act(actor, project, "allocate", item=first.pk, sprint=sprint.pk)
    for target in (sprint, other):
        with pytest.raises(ProjectConflict, match="ancestral ou descendente"):
            act(actor, project, "allocate", item=second.pk, sprint=target.pk)


def test_reparenting_cannot_introduce_allocation_overlap(scrum_setup):
    actor, project = scrum_setup
    first, second = item_for(actor, project, "A"), item_for(actor, project, "B")
    sprint = sprint_for(actor, project)
    for item in (first, second):
        act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    with pytest.raises(ValidationError, match="ancestral ou descendente"):
        update_task(actor=actor, task=second.delivery, parent=first.delivery)
    second.delivery.refresh_from_db()
    assert second.delivery.parent_id is None


def test_operational_lists_exclude_packages_and_milestones(scrum_setup, client):
    from work.services import emit_deadline_alerts

    actor, project = scrum_setup
    item = item_for(actor, project, "Pacote invisível na fila")
    task = task_for(actor, project, "Trabalho executável")
    milestone = task_for(
        actor,
        project,
        "Marco do projeto",
        structure_type="MILESTONE",
        due_date=project.planned_start,
        start_date=project.planned_start,
    )
    client.force_login(actor)
    for tab in ("mine", "managed", "following", "pools", "operation"):
        response = client.get(reverse("management:task-list"), {"tab": tab})
        ids = {t.pk for t in response.context["page"]}
        assert item.delivery_id not in ids and milestone.pk not in ids
        assert response.context["counters"]["open"] == 1
    response = client.get(reverse("task-list"))
    data = response.json()
    rows = data["results"] if isinstance(data, dict) else data
    assert {t["id"] for t in rows} == {str(task.pk)}
    assert client.get(reverse("task-detail", args=[item.delivery_id])).status_code == 200
    from django.utils import timezone

    from work.models import Task

    Task.objects.filter(pk__in=[item.delivery_id, milestone.pk]).update(due_date=timezone.localdate())
    assert emit_deadline_alerts()["sent"] == 0


def test_task_create_in_delivery_context_and_generic_type_guard(scrum_setup, client):
    actor, project = scrum_setup
    item = item_for(actor, project)
    client.force_login(actor)
    url = reverse("management:project-task-create", args=[project.pk]) + f"?parent={item.delivery_id}"
    payload = {
        "title": "Criada no contexto",
        "assignee": actor.pk,
        "structure_type": "ACTIVITY",
        "priority": "NORMAL",
        "kind": "EXECUTE",
        "position": 0,
    }
    assert client.post(url, payload).status_code == 302
    assert item.tasks.filter(title=payload["title"]).exists()
    payload.update(title="Pacote indevido", structure_type="PACKAGE", project=str(project.pk))
    response = client.post(reverse("management:task-create"), payload)
    assert response.status_code == 200
    assert "structure_type" in response.context["form"].errors


def test_existing_delivery_form(scrum_setup, client):
    actor, project = scrum_setup
    delivery = task_for(actor, project, "Entrega fora do backlog", structure_type="PACKAGE")
    client.force_login(actor)
    url = reverse("management:project-scrum-create", args=[project.pk, "backlog"]) + "?existing=1"
    assert client.post(url, {"delivery_id": str(delivery.pk)}).status_code == 302
    assert project.backlog_items.get().delivery_id == delivery.pk


@pytest.mark.parametrize("historical", [False, True])
def test_restricted_deliveries_hidden_across_scrum_views(scrum_setup, client, user_factory, historical):
    actor, project = scrum_setup
    item = item_for(actor, project, "Entrega confidencial")
    sprint = sprint_for(actor, project)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    if historical:
        act(actor, project, "remove", item=item.pk, sprint=sprint.pk)
    item.delivery.assignee = user_factory()
    item.delivery.source_managed = True
    item.delivery.source_type = "unavailable.source"
    item.delivery.save()
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.get(base + "scrum/")
    assert response.status_code == 200
    assert response.json()["backlog"] == []
    assert response.json()["sprints"][0]["items"] == []
    for url in (
        reverse("management:project-workspace", args=[project.pk, "backlog"]),
        reverse("management:project-workspace", args=[project.pk, "backlog"]) + "?view=kanban",
        reverse("management:project-scrum-detail", args=[project.pk, "sprints", sprint.pk]),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert item.title not in response.content.decode()
    for url in (
        base + f"scrum/backlog/{item.pk}/",
        reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk]),
        reverse("management:project-scrum-edit", args=[project.pk, "backlog", item.pk]),
    ):
        assert client.get(url).status_code == 403
    assert (
        client.patch(base + f"scrum/backlog/{item.pk}/", {}, content_type="application/json").status_code
        == 403
    )
    for operation in ("complete", "archive", "order_backlog", "allocate", "remove", "order_sprint"):
        response = client.post(
            base + "scrum/actions/",
            {"operation": operation, "item": str(item.pk), "sprint": str(sprint.pk), "direction": "up"},
            content_type="application/json",
        )
        assert response.status_code == 403
    item.refresh_from_db()
    assert item.state == "PENDING"


def test_accepted_delivery_cannot_lose_descendants_to_another_project(scrum_setup):
    from work.services import create_project

    actor, project = scrum_setup
    item = item_for(actor, project)
    child = task_for(actor, project, "Pacote filho", structure_type="PACKAGE", parent=item.delivery)
    act(actor, project, "complete", item=item.pk)
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Outro projeto",
        description="Outro projeto",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    with pytest.raises(ValidationError, match="Reabra"):
        update_task(actor=actor, task=child, project=other, parent=None)
    child.refresh_from_db()
    assert child.parent_id == item.delivery_id
    assert child.project_id == project.pk
    act(actor, project, "reopen", item=item.pk)
    child = update_task(actor=actor, task=child, project=other, parent=None)
    assert child.project_id == other.pk
