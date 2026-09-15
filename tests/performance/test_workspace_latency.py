from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.permissions import read_capability_snapshot
from tests.support.project_workspace import make_project_setup as make_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import Task, TaskDependency
from work.project_queries import outcomes, project_outcomes, workspace_data
from work.project_services import fingerprint, schedule_snapshot
from work.task_workflow import transition_options
from work.workspace_facts import WorkspaceFacts

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)


def test_summary_matches_workspace_without_constructing_editor(project_setup):
    actor, project = project_setup
    first = task_for(actor, project, "Pending")
    finished = task_for(actor, project, "Finished")
    Task.objects.filter(pk=finished.pk).update(status="DONE")
    cancelled = task_for(actor, project, "Cancelled")
    Task.objects.filter(pk=cancelled.pk).update(status="CANCELLED")
    TaskDependency.objects.create(
        predecessor=first, successor=cancelled, dependency_type="FS", created_by=actor
    )
    expected = workspace_data(project, actor)["outcomes"]
    with (
        patch("work.project_queries.workspace_data", side_effect=AssertionError("Loaded editor")),
        patch("work.gantt_services.capabilities", side_effect=AssertionError("Calculated actions")),
    ):
        assert outcomes(project, actor) == expected
        assert project_outcomes([project], actor)[project.pk] == expected


def test_graph_fingerprint_and_transition_options_match_live_paths(project_setup):
    actor, project = project_setup
    first = task_for(actor, project, "First")
    second = task_for(actor, project, "Second")
    TaskDependency.objects.create(predecessor=first, successor=second, dependency_type="FS", created_by=actor)
    expected = schedule_snapshot([project])
    facts = WorkspaceFacts([project])
    with CaptureQueriesContext(connection) as queries:
        actual = schedule_snapshot([project], facts=facts)
    assert not queries
    assert actual == expected
    assert fingerprint(actual) == fingerprint(expected)
    grouped = {task.parent_id for task in facts.tasks.values() if task.parent_id}
    for task in facts.tasks.values():
        original = Task.objects.select_related("project").get(pk=task.pk)
        assert transition_options(actor, task, grouped, facts=facts) == transition_options(
            actor, original, grouped
        )


def test_summary_queries_do_not_grow_with_task_count(project_setup):
    actor, project = project_setup
    task_for(actor, project, "One")
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as small:
        project_outcomes([project], actor)
    for i in range(15):
        task_for(actor, project, f"More {i}")
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as large:
        project_outcomes([project], actor)
    assert len(large) == len(small)


def test_summary_rejects_projects_without_detail_access(project_setup, user_factory):
    from django.core.exceptions import PermissionDenied

    actor, project = project_setup
    with pytest.raises(PermissionDenied):
        project_outcomes([project], user_factory())


def test_project_list_does_not_build_workspaces(client, project_setup):
    from django.urls import reverse

    actor, project = project_setup
    task_for(actor, project, "Summary only")
    client.force_login(actor)
    with patch("work.project_queries.workspace_data", side_effect=AssertionError("Loaded editor")):
        response = client.get(reverse("management:project-list"))
    assert response.status_code == 200
    assert next(p for p in response.context["page"] if p.pk == project.pk).outcomes


def test_database_cpu_split_keeps_total_and_memory_budget():
    from tests.performance.run import budgets

    original = budgets(4, 4)
    changed = budgets(4, 4, "database")
    assert sum(float(v) for k, v in changed.items() if k.endswith("CPU")) == pytest.approx(4)
    assert changed["PERF_DB_CPU"] == "1.2"
    assert changed["PERF_WEB_CPU"] == "2.4"
    assert {k: v for k, v in changed.items() if k.endswith("MEMORY")} == {
        k: v for k, v in original.items() if k.endswith("MEMORY")
    }


def test_module_availability_reuses_reads_and_observes_rollback():
    from django.db import transaction

    from core.models import ModuleConfiguration
    from core.module_access import current_availability, read_module_availability

    configuration = ModuleConfiguration.objects.create(disabled_keys=[])
    with read_module_availability(enabled=True):
        with CaptureQueriesContext(connection) as queries:
            for _ in range(5):
                assert current_availability().enabled("tasks")
        assert len(queries) == 1
        with pytest.raises(ValueError), transaction.atomic():
            configuration.disabled_keys = ["tasks"]
            configuration.save()
            assert not current_availability().enabled("tasks")
            raise ValueError("Rollback")
        assert current_availability().enabled("tasks")


def test_batched_summary_queries_do_not_grow_with_projects(project_setup):
    from work.services import create_project

    actor, project = project_setup
    task_for(actor, project, "Initial")
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as one:
        project_outcomes([project], actor)
    projects = [project]
    for i in range(4):
        other = create_project(
            actor=actor,
            manager=actor,
            code=f"BATCH-{i}",
            title=f"Batched {i}",
            description="Summary",
            planned_start=project.planned_start,
            planned_end=project.planned_end,
        )
        Task.objects.create(project=other, title="Leaf", assignee=actor)
        projects.append(other)
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as many:
        summaries = project_outcomes(projects, actor)
    assert len(summaries) == 5
    assert len(many) == len(one)


def test_summary_preserves_hidden_source_dependency_conflict(project_setup, user_factory):
    actor, project = project_setup
    visible = task_for(actor, project, "Visible successor")
    hidden = Task.objects.create(
        project=project,
        title="Hidden predecessor",
        source_managed=True,
        source_type="unknown",
        source_key="summary-private",
        assignee=user_factory(),
    )
    TaskDependency.objects.create(
        predecessor=hidden, successor=visible, dependency_type="FS", created_by=actor
    )
    expected = workspace_data(project, actor)["outcomes"]
    assert expected["dependency_conflict"]
    assert project_outcomes([project], actor)[project.pk] == expected


def test_portfolio_summaries_do_not_materialize_task_models(project_setup):
    from work.ppm_queries import ManagementData

    actor, project = project_setup
    task_for(actor, project, "Lightweight portfolio fact")
    with patch.object(Task, "from_db", side_effect=AssertionError("Materialized full task")):
        data = ManagementData(actor)
    assert data.project_metrics[project.pk]["tasks_total"] == 1


def test_portfolio_filter_runs_before_task_materialization(project_setup):
    from work.ppm_queries import ManagementData

    actor, project = project_setup
    task_for(actor, project, "Not in completed projects")
    with patch("work.ppm_queries._SummaryTask", side_effect=AssertionError("Loaded excluded task")):
        data = ManagementData(actor, project_filters={"status": "COMPLETED"})
    assert not data.objects["project"]


@pytest.mark.parametrize("global_assignment", [False, True])
def test_scope_helpers_reuse_snapshot_without_changing_authority(user_factory, unit, global_assignment):
    from core.models import AccessRole, CapabilityCode, RoleAssignment
    from core.permissions import globally_scoped

    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="LATENCY_SCOPE", name="Scope test")
    role.capabilities.add("management.tasks.read")
    RoleAssignment.objects.create(user=actor, role=role, unit=None if global_assignment else unit)
    expected = globally_scoped(actor, capability=CapabilityCode.TASKS_MANAGE)
    assert expected is global_assignment
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as queries:
        for _ in range(10):
            assert globally_scoped(actor, capability=CapabilityCode.TASKS_MANAGE) is expected
            assert globally_scoped(actor, [CapabilityCode.TASKS_MANAGE]) is expected
    assert len(queries) == 1
    with read_capability_snapshot(actor):
        assert globally_scoped(actor, capability=CapabilityCode.TASKS_MANAGE) is expected
        role.active = False
        role.save()
        assert not globally_scoped(actor, capability=CapabilityCode.TASKS_MANAGE)
