"""Monitoring of an executable process by project and by the kind of record it runs for, and the summary on a
project's Processes tab."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from governance.bpms_models import ProcessInstance
from governance.models import ActivityOccurrence, ProcessExecution
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import run_jobs
from tests.support.project_processes import begin, world
from tests.support.project_processes import step_task as task_at
from work.flow_types import get_flow_type

actors = _fixture_actors
process = _fixture_process
world = world

pytestmark = pytest.mark.django_db
RENEWAL = "contract-renewal"


def outside(w):
    """A run outside the project, for a contract renewal, held by an incident (its task was cancelled)."""
    instance = engine.start(
        w.owner, w.process, business_key="Outside", responsibilities={"executor": f"user:{w.owner.pk}"}
    )
    run_jobs()
    # One open run per record of a kind: each its own record.
    ProcessInstance.objects.filter(pk=instance.pk).update(context=RENEWAL, subject_id=str(instance.pk))
    task = task_at(instance, "Prepare")
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    return instance


def panel(client, w, **query):
    return client.get(
        reverse("management:process-monitoring-detail", args=[f"itprocess:{w.process.pk}"]), query
    )


def test_the_panel_of_an_executable_process_filters_by_project_and_by_what_it_runs_for(world, client):
    w = world
    begin(w)
    outside(w)
    client.force_login(w.operator)  # operates the process and is on the team

    page = panel(client, w)
    scope = page.context["engine_scope"]
    assert [value for value, _label in scope["projects"]] == [str(w.project.pk)]
    assert scope["contexts"] == [(RENEWAL, str(get_flow_type(RENEWAL).label))]
    assert (page.context["summary"]["running"], scope["incidents"]) == (2, 1)
    assert sum(count for _label, count in scope["schedule_rows"]) == 2  # on track, at risk or late
    assert [row["p80"] for row in page.context["stays"]] == [None]  # only running stays yet
    html = page.content.decode()
    assert 'name="project"' in html and 'name="context"' in html and "80th percentile" in html

    page = panel(client, w, project=str(w.project.pk))
    assert (page.context["summary"]["running"], page.context["engine_scope"]["incidents"]) == (1, 0)
    # The filter follows the links to the executions behind the figures.
    assert f"state=RUNNING&amp;project={w.project.pk}" in page.content.decode()
    listing = client.get(
        reverse("management:process-execution-list", args=[f"itprocess:{w.process.pk}"]),
        {"project": str(w.project.pk)},
    )
    assert [row.subject_label for row in listing.context["page"]] == ["Product X"]

    page = panel(client, w, context=RENEWAL)
    assert (page.context["summary"]["running"], page.context["engine_scope"]["incidents"]) == (1, 1)


def test_projects_are_offered_only_to_who_sees_them_and_a_hidden_one_does_not_filter(world, client):
    w = world
    begin(w)
    outside(w)
    client.force_login(w.owner)  # reads the process, off the team
    page = panel(client, w, project=str(w.project.pk))
    assert page.context["engine_scope"]["projects"] == []
    assert page.context["summary"]["running"] == 2


def test_the_processes_tab_sums_up_runs_late_steps_incidents_and_projected_ends(world, client):
    w = world
    late, paused = begin(w), begin(w, business_key="Product Y")
    cancelled = begin(w, business_key="Product Z")
    engine.cancel(w.manager, cancelled, reason="Duplicate")
    for instance in (late, paused):
        task = task_at(instance, "Prepare")
        yesterday = timezone.localdate() - timedelta(days=1)
        type(task).objects.filter(pk=task.pk).update(start_date=yesterday, due_date=yesterday)
    engine.suspend(w.operator, paused, reason="Supplier strike")  # paused, not late
    client.force_login(w.member)
    page = client.get(reverse("management:project-processes", args=[w.project.pk]))
    summary = page.context["summary"]
    assert (summary["running"], summary["paused"], summary["completed"]) == (1, 1, 0)
    assert (summary["late_steps"], summary["incidents"]) == (1, 0)
    late.refresh_from_db()
    assert summary["projected_end"] == late.projected_end
    html = page.content.decode()
    assert "Late steps" in html and "Projected end" in html


def test_the_panel_reads_the_same_queries_however_many_runs_it_filters(world, client):
    w = world
    begin(w)
    outside(w)
    client.force_login(w.operator)
    query = {"project": str(w.project.pk)}
    with CaptureQueriesContext(connection) as few:
        panel(client, w, **query)
    for n in range(3):
        begin(w, business_key=f"Product {n}")
        outside(w)
    with CaptureQueriesContext(connection) as more:
        page = panel(client, w, **query)
    assert page.context["summary"]["running"] == 4
    assert len(more) == len(few)
    # The runs are matched in the database: no query lists their ids.
    sql = " ".join(query["sql"] for query in more.captured_queries)
    assert not [
        pk for pk in ProcessInstance.objects.values_list("pk", flat=True) if pk.hex in sql or str(pk) in sql
    ]


def test_the_stays_of_an_executable_process_show_their_80th_percentile(world, client):
    w = world
    instance = begin(w)
    observed = ProcessExecution.objects.get(subject_id=str(instance.pk))
    now = timezone.now()
    for attempt, elapsed in enumerate((1, 2, 3, 4, 5), start=2):
        ActivityOccurrence.objects.create(
            execution=observed,
            activity="UT-0003",
            attempt=attempt,
            entered_at=now - timedelta(days=elapsed, hours=1),
            exited_at=now - timedelta(hours=1),
        )
    client.force_login(w.operator)
    row = next(row for row in panel(client, w).context["stays"] if row["activity"] == "UT-0003")
    assert (row["median"], row["p80"], row["p90"]) == (3, 4.2, 4.6)


def test_the_incidents_link_lists_what_the_panel_counts_for_a_kind_of_record(world, client):
    w = world
    begin(w)
    held = outside(w)
    client.force_login(w.operator)
    scope = panel(client, w, context=RENEWAL).context["engine_scope"]
    assert scope["incidents"] == 1 and f"context={RENEWAL}" in scope["incidents_url"]
    assert [row.pk for row in client.get(scope["incidents_url"]).context["page"]] == [held.pk]


@pytest.mark.postgres
def test_the_panel_filters_by_project_and_by_kind_of_record_on_postgresql(world, client):
    """The PostgreSQL branch of ``_runs_of`` and ``_executions_of``: the instance id cast to text."""
    assert connection.vendor == "postgresql"
    test_the_panel_of_an_executable_process_filters_by_project_and_by_what_it_runs_for(world, client)
