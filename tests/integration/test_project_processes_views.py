"""Processes in projects, on the pages: the project's Processes tab, starting, changing who performs and
cancelling there, the instance page for the team, the task page of a step, the markers and the owner's toggle."""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import AccessRole, AuditEvent, Capability
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import adopt, run_jobs
from tests.support.project_processes import available, begin, model, person, pool, world
from tests.support.project_processes import step_task as task_at
from work.models import ProjectMember

actors = _fixture_actors
process = _fixture_process
world = world

pytestmark = pytest.mark.django_db


def tab(w):
    return reverse("management:project-processes", args=[w.project.pk])


def start_url(w):
    return reverse("management:project-process-start", args=[w.project.pk])


def test_the_team_sees_the_runs_of_the_project_and_its_manager_acts_on_them(world, client):
    w = world
    begin(w)
    client.force_login(w.member)
    page = client.get(tab(w)).content.decode()
    assert "Product X" in page and "Case handling" in page and "Prepare" in page
    assert 'data-label="Pending tasks">1<' in page
    assert "Start process" not in page and "Change who performs" not in page
    assert 'aria-current="page" href="' + tab(w) in page  # the tab is the current one

    client.force_login(w.manager)
    page = client.get(tab(w)).content.decode()
    assert start_url(w) in page
    assert "Change who performs" in page and "Cancel instance" in page
    assert 'for="holder-' in page  # each responsibility's field has its label


def test_the_manager_starts_a_process_and_a_form_sent_twice_starts_once(world, client):
    w = world
    client.force_login(w.manager)
    page = client.get(start_url(w)).content.decode()
    assert "Executor" in page and "Reviewer" in page and "Delivery" in page
    assert "Don&#x27;t use personal data" in page
    assert f'<option value="{w.delivery.pk}" selected>' in page  # the only open delivery
    start_key = re.search(r'name="start_key" value="([0-9a-f]+)"', page).group(1)
    data = {
        "business_key": "Product Y",
        "parent": w.delivery.pk,
        "resp_executor": f"user:{w.member.pk}",
        "resp_reviewer": pool(),
        "start_key": start_key,
    }
    response = client.post(start_url(w), data)
    assert response.status_code == 302 and response.url.startswith(tab(w))
    response = client.post(start_url(w), data)  # sent again
    assert response.status_code == 302
    instance = w.project.process_instances.get()
    assert instance.business_key == "Product Y" and instance.start_key == start_key
    run_jobs()
    assert task_at(instance, "Prepare").assignee == w.member


def test_a_start_the_engine_refuses_says_why_on_the_form(world, client, user_factory):
    w = world
    # On the team, but unable to carry out tasks in the step's unit.
    reader = AccessRole.objects.create(code="READS", name="Reads projects")
    reader.capabilities.add(Capability.objects.get(code="portfolio.projects.read"))
    idle = person(user_factory, reader, w.unit)
    ProjectMember.objects.create(project=w.project, user=idle, unit=w.unit, added_by=w.manager)
    client.force_login(w.manager)
    response = client.post(
        start_url(w),
        {
            "business_key": "Product Z",
            "parent": w.delivery.pk,
            "resp_executor": f"user:{idle.pk}",
            "resp_reviewer": pool(),
            "start_key": "k1",
        },
    )
    page = response.content.decode()
    assert response.status_code == 200 and 'role="alert"' in page
    assert "can&#x27;t carry out tasks in" in page
    assert not w.project.process_instances.exists()
    response = client.post(start_url(w), {"start_key": "k2"})  # the required fields, inline
    assert response.context["form"].errors.keys() >= {"business_key", "parent", "resp_executor"}


def test_the_manager_changes_who_performs_and_cancels_with_a_reason(world, client):
    w = world
    instance = begin(w)
    client.force_login(w.manager)
    url = reverse("management:project-process-responsibility", args=[w.project.pk, instance.pk])
    response = client.post(url, {"key": "executor", "value": f"user:{w.operator.pk}"})
    assert response.status_code == 302
    assert task_at(instance, "Prepare").assignee == w.operator

    cancel = reverse("management:project-process-cancel", args=[w.project.pk, instance.pk])
    client.post(cancel, {"reason": " "})
    instance.refresh_from_db()
    assert instance.state == "RUNNING"
    client.post(cancel, {"reason": "Not needed"})
    instance.refresh_from_db()
    assert instance.state == "TERMINATED"


def test_a_member_neither_changes_who_performs_nor_cancels(world, client):
    w = world
    instance = begin(w)
    client.force_login(w.member)
    client.post(
        reverse("management:project-process-responsibility", args=[w.project.pk, instance.pk]),
        {"key": "executor", "value": f"user:{w.operator.pk}"},
        HTTP_REFERER=tab(w),
    )
    client.post(
        reverse("management:project-process-cancel", args=[w.project.pk, instance.pk]),
        {"reason": "Not needed"},
        HTTP_REFERER=tab(w),
    )
    instance.refresh_from_db()
    assert instance.state == "RUNNING" and instance.responsibilities["executor"] == f"user:{w.member.pk}"


def test_the_team_opens_the_instance_page_and_only_the_manager_reads_its_variables(world, client):
    w = world
    instance = begin(w)
    url = reverse("management:process-instance-detail", args=[instance.pk])
    client.force_login(w.member)
    page = client.get(url).content.decode()
    assert "Prepare" in page and "Decision" in page  # current step and the history's decisions
    assert 'id="variables-heading"' not in page
    assert reverse("management:task-detail", args=[task_at(instance, "Prepare").pk]) in page
    assert "Cancel instance" not in page

    client.force_login(w.manager)
    page = client.get(url).content.decode()
    assert 'id="variables-heading"' in page and "Cancel instance" in page
    assert "Correct a variable" not in page and "Retry" not in page


def test_the_task_page_of_a_step_links_its_run_and_says_why_it_cannot_finish_yet(world, client):
    w = world
    instance = begin(w)
    prepare = task_at(instance, "Prepare")
    client.force_login(w.member)
    page = client.get(reverse("management:task-detail", args=[prepare.pk])).content.decode()
    assert reverse("management:process-instance-detail", args=[instance.pk]) in page
    origin = page.split('id="task-provenance"', 1)[1].split("</section>", 1)[0]
    assert "Case handling" in origin and "BPM." in origin and "Open instance" in origin
    assert "Product X" in page

    from work import services as work

    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    work.transition_task(actor=w.member, task=prepare, target_status="DONE")
    run_jobs()
    review = task_at(instance, "Review")
    work.assign_task(actor=w.manager, task=review, assignee=w.operator)
    review.refresh_from_db()
    work.transition_task(actor=w.operator, task=review, target_status="IN_PROGRESS")
    client.force_login(w.operator)
    page = client.get(reverse("management:task-detail", args=[review.pk])).content.decode()
    assert "Must be someone other than who performed Prepare." in page
    assert 'id="process-step-gate"' in page
    assert reverse("management:task-transition", args=[review.pk, "done"]) not in page
    assert "Choose Verdict before completing this step." in page
    assert re.search(r"Verdict <span class=\"ui-badge ui-tone-primary\">Decision</span>", page)


def test_process_steps_carry_a_marker_on_the_list_and_the_board(world, client):
    w = world
    begin(w)
    client.force_login(w.manager)
    for view in ("work", "kanban"):
        page = client.get(reverse("management:project-workspace", args=[w.project.pk, view])).content.decode()
        assert "Process step" in page, view


def test_only_the_owner_offers_the_version_to_projects_and_it_is_audited(world, client):
    w = world
    url = reverse("management:process-project-use", args=[w.process.pk])
    detail = reverse("management:process-detail", args=[w.process.pk])
    client.force_login(w.operator)
    client.post(url, {"enable": "0"}, HTTP_REFERER=detail)
    assert engine.live_deployment(w.process).project_use
    assert "Stop offering to projects" not in client.get(detail).content.decode()

    client.force_login(w.owner)
    assert "Stop offering to projects" in client.get(detail).content.decode()
    client.post(url, {"enable": "0"})
    assert not engine.live_deployment(w.process).project_use
    page = client.get(detail).content.decode()
    assert "The project team will see this process's tasks" in page
    client.post(url, {"enable": "1"})
    assert engine.live_deployment(w.process).project_use
    events = AuditEvent.objects.filter(
        action="WORKFLOW_BPMS_PROJECT_USE_CHANGED", object_id=str(engine.live_deployment(w.process).pk)
    )
    assert [event.metadata["project_use"] for event in events.order_by("occurred_at", "id")] == [False, True]


def test_a_version_that_cannot_run_in_a_project_is_not_offered(world, actors, client):
    w = world
    other = another(w.process, "BPX")
    xml = definitions(
        chain(
            element(
                "startEvent",
                "SE-0001",
                '<bpmn:timerEventDefinition id="TED_1"><bpmn:timeCycle>R5/P1D</bpmn:timeCycle></bpmn:timerEventDefinition>',
            ),
            ("userTask", "UT-0002", {"govtic__performer": "owner", "name": "Follow up"}),
            ("endEvent", "EE-0099"),
        )
    )
    adopt(actors, other, xml)
    client.force_login(w.owner)
    page = client.get(reverse("management:process-detail", args=[other.pk])).content.decode()
    assert "This version can't run in projects:" in page
    assert "The process can run in a project only with a start by a person or on a project event." in page
    assert 'disabled aria-describedby="project-use-problems"' in page
    url = reverse("management:process-project-use", args=[other.pk])
    client.post(url, {"enable": "1"}, HTTP_REFERER=url)
    assert not engine.live_deployment(other).project_use


def test_the_instances_list_filters_by_project(world, client):
    w = world
    begin(w)
    engine.start(
        w.owner, w.process, business_key="Outside", responsibilities={"executor": f"user:{w.owner.pk}"}
    )
    client.force_login(w.operator)  # on the team: the project is offered
    url = reverse("management:process-instance-list")
    page = client.get(url).content.decode()
    assert "Outside" in page and "Product X" in page and "PRJ-1 · Rollout" in page
    page = client.get(url, {"project": str(w.project.pk)}).content.decode()
    assert "Outside" not in page and "Product X" in page
    client.force_login(w.owner)  # reads the process, off the team: lists the run, not the project
    page = client.get(url).content.decode()
    assert "Product X" in page and "PRJ-1 · Rollout" not in page


def test_the_tab_reads_the_same_queries_however_many_runs_it_lists(world, client):
    w = world
    begin(w)
    client.force_login(w.manager)
    with CaptureQueriesContext(connection) as one:
        client.get(tab(w))
    for n in range(3):
        begin(w, business_key=f"Product {n}")
    with CaptureQueriesContext(connection) as four:
        page = client.get(tab(w)).content.decode()
    assert page.count("Change who performs") == 4
    assert len(four) == len(one)


def test_choosing_another_process_reloads_the_start_form(world, actors, client):
    w = world
    other = another(w.process, "BPX")
    available(actors, other, model(w.template, prepare="owner"))
    client.force_login(w.manager)
    page = client.get(start_url(w)).content.decode()
    assert '<select class="ui-select" id="heading-choice" name="process" required>' in page
    assert "Choose the process to start." in page and "Executor" not in page
    page = client.get(start_url(w), {"process": str(w.process.pk)}).content.decode()
    assert f'<option value="{w.process.pk}" selected>' in page and "Executor" in page


def test_task_edit_unchanged_source_managed_task_redirects_without_error(world, client):
    from tests.support.client import without_analysis

    w = world
    instance = begin(w)
    prepare = task_at(instance, "Prepare")
    client.force_login(w.manager)
    url = reverse("management:task-edit", args=[prepare.pk])
    response = client.post(
        url,
        {
            "start_date": prepare.start_date.isoformat(),
            "due_date": prepare.due_date.isoformat(),
        },
    )
    assert response.status_code == 302
    assert without_analysis(response.url) == reverse("management:task-detail", args=[prepare.pk])
    prepare.refresh_from_db()
    assert not prepare.source_snapshot.get("dates_by_project")
