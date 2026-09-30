from unittest.mock import patch

import pytest
from django.urls import reverse

from tests.support.project_workspace import make_project_setup as make_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import Task, TaskDependency
from work.project_queries import hydrate_workspace_rows, workspace_data, workspace_outline

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)


def populate(actor, project, count=65):
    first = task_for(actor, project, "Paged 000")
    Task.objects.bulk_create(
        [
            Task(
                project=project,
                parent=first.parent,
                title=f"Paged {i:03}",
                assignee=actor,
                start_date=first.start_date,
                due_date=first.due_date,
                position=i,
                board_position=i,
            )
            for i in range(1, count)
        ]
    )
    return first


def test_outline_and_page_details_preserve_full_rollups(project_setup):
    actor, project = project_setup
    first = populate(actor, project)
    other = Task.objects.filter(project=project, title="Paged 064").get()
    TaskDependency.objects.create(predecessor=other, successor=first, created_by=actor)
    full = workspace_data(project, actor)
    outline = workspace_outline(project, actor)
    assert outline["outcomes"] == full["outcomes"]
    full_rows = {row["id"]: row for row in full["tasks"]}
    for row in outline["tasks"]:
        for key in ("status", "progress", "start", "end", "group", "blocked_start", "blocked_finish"):
            assert row[key] == full_rows[row["id"]][key]
    selected = [row for row in outline["tasks"] if row["id"] == str(first.pk)]
    detailed = hydrate_workspace_rows(project, actor, outline["tasks"], selected)[0]
    for key in ("transitions", "board_actions", "pending_dependencies", "can_order", "parent_title"):
        assert detailed[key] == full_rows[str(first.pk)][key]


def test_list_bounds_actions_and_keeps_totals(client, project_setup):
    from work.gantt_services import capabilities

    actor, project = project_setup
    populate(actor, project)
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "work"])
    with (
        patch("work.project_queries.workspace_data", side_effect=AssertionError("Full workspace")),
        patch("work.gantt_services.capabilities", wraps=capabilities) as actions,
        patch.object(Task, "from_db", wraps=Task.from_db) as models,
    ):
        first = client.get(url)
        assert first.status_code == 200
        assert len(first.context["execution_rows"]) == 30
        assert actions.call_count == 30
        assert models.call_count <= 65
        assert first.context["workspace_summary"]["total"] == 65
    second = client.get(url, {"page": 2})
    assert {r["id"] for r in first.context["rows"]}.isdisjoint(r["id"] for r in second.context["rows"])
    assert second.context["outcomes"] == first.context["outcomes"]
    last = client.get(url, {"page": 99999})
    assert len(last.context["execution_rows"]) == 5


@pytest.mark.parametrize("tab", ["team", "history"])
def test_non_task_tabs_do_not_build_task_actions(client, project_setup, tab):
    actor, project = project_setup
    populate(actor, project, 2)
    client.force_login(actor)
    with patch("work.gantt_services.capabilities", side_effect=AssertionError("Task actions")):
        response = client.get(reverse("management:project-workspace", args=[project.pk, tab]))
    assert response.status_code == 200
    assert response.context["outcomes"]["execution"] == 0
    if tab == "history":
        assert len(response.context["history_page"]) <= 30


def test_kanban_batches_have_full_counts_and_next_unloaded_anchor(client, project_setup):
    actor, project = project_setup
    populate(actor, project)
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "kanban"])
    first = client.get(url)
    cards = dict((status, cards) for status, _, cards, _limit in first.context["columns"])["TODO"]
    assert len(cards) == 30
    assert cards.paginator.count == 65
    second = client.get(url, {"page_TODO": 2})
    next_cards = dict((status, cards) for status, _, cards, _limit in second.context["columns"])["TODO"]
    assert cards.next_task == next_cards[0]["id"]
    assert first.context["board_version"] == second.context["board_version"]
    Task.objects.filter(pk=next_cards[0]["id"]).update(title="Changed concurrently")
    assert client.get(url).context["board_version"] != first.context["board_version"]


def test_ppm_deferred_facts_only_load_selected_projects(project_setup):
    from work.ppm_queries import ManagementData

    actor, project = project_setup
    populate(actor, project, 2)
    data = ManagementData(actor, defer_task_facts=True)
    assert not data.tasks
    assert not data.project_metrics
    data.load_task_facts([project.pk])
    assert set(data.tasks) == {project.pk}
    assert data.project_metrics[project.pk] == ManagementData(actor).project_metrics[project.pk]


def test_ppm_page_keeps_dependencies_from_other_pages(project_setup):
    from work.ppm_queries import ManagementData
    from work.services import create_project

    actor, project = project_setup
    successor = task_for(actor, project, "Visible successor")
    other = create_project(
        actor=actor,
        manager=actor,
        code="OTHER-PAGE",
        title="Other page",
        description="Test",
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    predecessor = Task.objects.create(project=other, title="Other page predecessor", assignee=actor)
    TaskDependency.objects.create(predecessor=predecessor, successor=successor, created_by=actor)
    expected = ManagementData(actor)
    paged = ManagementData(actor, defer_task_facts=True)
    paged.load_task_facts([project.pk])
    assert other.pk not in paged.tasks
    assert paged.pending[f"project:{project.pk}"] == expected.pending[f"project:{project.pk}"] == 1
    assert paged.operational == expected.operational
    # Loading only the predecessor's project keeps the edge, and reloading never counts it twice.
    reverse = ManagementData(actor, defer_task_facts=True)
    reverse.load_task_facts([other.pk])
    assert reverse.operational == expected.operational
    reverse.load_task_facts([project.pk])
    assert reverse.operational == expected.operational
    assert reverse.pending[f"project:{project.pk}"] == 1


def test_hidden_source_predecessor_remains_anonymous_on_page(project_setup, user_factory):
    actor, project = project_setup
    successor = task_for(actor, project, "Visible")
    hidden = Task.objects.create(
        project=project,
        title="Private predecessor",
        assignee=user_factory(),
        source_managed=True,
        source_type="unknown",
        source_key="pagination-private",
    )
    TaskDependency.objects.create(predecessor=hidden, successor=successor, created_by=actor)
    outline = workspace_outline(project, actor)
    assert str(hidden.pk) not in {row["id"] for row in outline["tasks"]}
    selected = [row for row in outline["tasks"] if row["id"] == str(successor.pk)]
    row = hydrate_workspace_rows(project, actor, outline["tasks"], selected)[0]
    assert row["blocked_by_dependency"]
    assert "Private predecessor" not in str(row["pending_dependencies"])
    assert row["pending_dependencies"]


def test_move_before_unloaded_card_preserves_remaining_order(project_setup):
    from work.project_services import move_card

    actor, project = project_setup
    moved = populate(actor, project)
    remaining = list(
        Task.objects.filter(project=project, structure_type="ACTIVITY")
        .exclude(pk=moved.pk)
        .order_by("board_position", "pk")
        .values_list("pk", flat=True)
    )
    anchor = Task.objects.get(pk=remaining[29])
    move_card(actor=actor, task=moved, version=moved.updated_at.isoformat(), before=anchor.pk)
    actual = list(
        Task.objects.filter(project=project, structure_type="ACTIVITY")
        .order_by("board_position", "pk")
        .values_list("pk", flat=True)
    )
    assert [pk for pk in actual if pk != moved.pk] == remaining
    assert actual[actual.index(moved.pk) + 1] == anchor.pk


@pytest.mark.parametrize("ppm", [True, False])
def test_project_list_reuses_health_and_progress_without_template_queries(client, project_setup, ppm):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.models import ModuleConfiguration

    actor, project = project_setup
    populate(actor, project, 3)
    done = Task.objects.filter(project=project, structure_type="ACTIVITY").last()
    Task.objects.filter(pk=done.pk).update(status="DONE")
    if not ppm:
        ModuleConfiguration.objects.create(disabled_keys=["ppm"])
    expected = project.health, project.progress_percent
    client.force_login(actor)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:project-list"), {"status": "ACTIVE"})
    assert response.status_code == 200
    shown = next(item for item in response.context["page"] if item.pk == project.pk)
    assert (shown.list_health, shown.list_progress) == expected
    assert not [
        q for q in queries if 'COUNT(*) AS "__count" FROM "work_task" LEFT OUTER JOIN "work_task"' in q["sql"]
    ]
