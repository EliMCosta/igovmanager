"""The project plans the dates of its process steps not started yet (page, API, Gantt, schedule simulation),
which the process's reprojection then leaves alone; process steps as successors of the project's tasks; the
forecast of the steps a process that plans no tasks has not reached."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from governance.services import bpms_engine as engine
from governance.services import bpms_plan
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import run_jobs
from tests.support.gantt_editor import review
from tests.support.planning_helpers import save_reviewed_dependency
from tests.support.project_processes import available, begin, pool, world
from tests.support.project_processes import step_task as task_at
from tests.support.project_workspace import task_for
from work import services as work
from work.adapters import source_transition_blocker
from work.gantt_services import apply_gantt, editor_data
from work.models import Project, Task
from work.project_services import WorkCalendar, apply_schedule, save_dependency, simulate_schedule

actors = _fixture_actors
process = _fixture_process
world = world

pytestmark = pytest.mark.django_db


def planned(instance, name):
    """The planned task of the step ``name``, its token not there yet."""
    ident = next(key for key, node in instance.deployment.graph["nodes"].items() if node["name"] == name)
    return Task.objects.get(source_key=f"{engine.SOURCE}:{instance.pk}:{ident}")


def later(w, task, days):
    calendar = WorkCalendar(w.project)
    return calendar.add(task.start_date, days), calendar.add(task.due_date, days)


def depend(w, predecessor, successor, kind="FS"):
    return save_dependency(
        actor=w.manager,
        instance=None,
        predecessor=predecessor,
        successor=successor,
        lag=0,
        dependency_type=kind,
    )


def test_the_manager_plans_a_step_not_started_yet_on_its_page_and_the_api(world, client):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    deadline = prepare.deadline
    assert deadline
    url = reverse("management:task-edit", args=[prepare.pk])

    client.force_login(w.member)
    assert client.get(url).status_code == 403
    with pytest.raises(PermissionDenied, match="Only the project manager plans"):
        work.update_task(actor=w.member, task=prepare, due_date=prepare.due_date + timedelta(days=1))

    client.force_login(w.manager)
    detail = client.get(reverse("management:task-detail", args=[prepare.pk]))
    assert url in detail.content.decode()
    form = client.get(url).context["form"]
    assert set(form.fields) == {"start_date", "due_date"}
    start, due = later(w, prepare, 3)
    response = client.post(url, {"start_date": start, "due_date": due, "title": "Renamed"})
    assert response.status_code == 302, response.context["form"].errors
    prepare.refresh_from_db()
    assert (prepare.start_date, prepare.due_date, prepare.deadline) == (start, due, deadline)
    assert prepare.title != "Renamed" and prepare.source_snapshot["dates_by_project"]
    assert "Planned after the step's deadline." in prepare.schedule_warnings

    api = f"/api/v1/tasks/{review_task.pk}/"
    assert client.patch(api, {"title": "Renamed"}, content_type="application/json").status_code == 400
    start, due = later(w, review_task, 2)
    response = client.patch(
        api, {"start_date": start.isoformat(), "due_date": due.isoformat()}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    review_task.refresh_from_db()
    assert (review_task.start_date, review_task.due_date) == (start, due)
    client.force_login(w.member)
    response = client.patch(api, {"due_date": due.isoformat()}, content_type="application/json")
    assert response.status_code == 403


def test_the_api_plans_a_step_whose_change_moves_a_project_task_after_its_preview(world, client):
    w = world
    prepare = task_at(begin(w), "Prepare")
    report = task_for(w.manager, w.project, "Report", parent=w.delivery)
    save_reviewed_dependency(
        actor=w.manager, instance=None, predecessor=prepare, successor=report, lag=0, dependency_type="FS"
    )
    client.force_login(w.manager)
    api = f"/api/v1/tasks/{prepare.pk}/"
    start, due = later(w, prepare, 3)
    body = {"start_date": start.isoformat(), "due_date": due.isoformat()}
    response = client.patch(api, body, content_type="application/json")
    assert response.status_code == 409, response.content
    token = response.json()["error"]["detail"]["token"]
    response = client.patch(api, {**body, "preview_token": token}, content_type="application/json")
    assert response.status_code == 200, response.content
    prepare.refresh_from_db()
    assert (prepare.start_date, prepare.due_date) == (start, due)


def test_nobody_cancels_a_step_not_reached_yet(world):
    w = world
    review_task = planned(begin(w), "Review")
    assert (
        source_transition_blocker(review_task, "CANCELLED", w.owner) == "Cancelling belongs to its process."
    )
    with pytest.raises(ValidationError):
        work.transition_task(actor=w.owner, task=review_task, target_status="CANCELLED", justification="No")
    review_task.refresh_from_db()
    assert review_task.status == "TODO"


def test_a_started_step_keeps_its_dates_its_process_s(world):
    w = world
    prepare = task_at(begin(w), "Prepare")
    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    with pytest.raises(ValidationError, match="controlled by the source module"):
        work.update_task(actor=w.manager, task=prepare, due_date=prepare.due_date + timedelta(days=1))
    rows = {row["id"]: row for row in editor_data(actor=w.manager, project=w.project)["tasks"]}
    assert not rows[str(prepare.pk)]["capabilities"]["dates"]


def test_reprojection_and_arrival_keep_the_dates_the_project_planned(world):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    start, due = later(w, review_task, 5)
    work.update_task(actor=w.manager, task=review_task, start_date=start, due_date=due)
    bpms_plan.reproject(instance.pk, today=start + timedelta(days=30))
    review_task.refresh_from_db()
    assert (review_task.start_date, review_task.due_date) == (start, due)

    work.transition_task(actor=w.member, task=prepare, target_status="DONE")
    run_jobs()
    review_task.refresh_from_db()
    assert not review_task.source_snapshot.get("planned")  # its token took it on
    assert (review_task.start_date, review_task.due_date) == (start, due)
    assert review_task.source_snapshot["dates_by_project"]


def test_the_manager_plans_a_step_on_the_gantt_and_the_schedule_simulation(world):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    rows = {row["id"]: row for row in editor_data(actor=w.manager, project=w.project)["tasks"]}
    assert rows[str(review_task.pk)]["capabilities"]["dates"]
    rows = {row["id"]: row for row in editor_data(actor=w.member, project=w.project)["tasks"]}
    assert not rows[str(review_task.pk)]["capabilities"]["dates"]

    start, due = later(w, review_task, 4)
    op = {"type": "dates", "ref": str(review_task.pk), "start": start, "end": due}
    apply_gantt(actor=w.manager, project=w.project, token=review(w.manager, w.project, [op])["token"])
    review_task.refresh_from_db()
    assert (review_task.start_date, review_task.due_date) == (start, due)
    assert review_task.source_snapshot["dates_by_project"]
    refused = review(
        w.manager, w.project, [{"type": "scheduling", "ref": str(review_task.pk), "deadline": due}]
    )
    assert "controlled by the source module" in " ".join(refused["conflicts"])

    # calculate_schedule takes the step as one of the project's to move, not as fixed.
    start, due = later(w, prepare, 1)
    changes = {str(prepare.pk): {"start": start, "end": due}}
    result = simulate_schedule(actor=w.manager, project=w.project, changes=changes)
    assert not result["conflicts"]
    apply_schedule(actor=w.manager, project=w.project, token=result["token"])
    prepare.refresh_from_db()
    assert (prepare.start_date, prepare.due_date) == (start, due)
    assert prepare.source_snapshot["dates_by_project"]


@pytest.mark.parametrize("path", ["gantt", "simulation"])
def test_a_step_the_projects_scheduling_moves_along_keeps_the_projects_dates(world, path):
    w = world
    prepare = task_at(begin(w), "Prepare")
    inputs = task_for(w.manager, w.project, "Gather inputs", parent=w.delivery, scheduling_mode="MANUAL")
    Task.objects.filter(pk=inputs.pk).update(start_date=prepare.start_date, due_date=prepare.start_date)
    inputs.refresh_from_db()
    # A step is scheduled by hand, so nothing moves it along today; were one automatic, both paths agree.
    Task.objects.filter(pk=prepare.pk).update(scheduling_mode="AUTO", working_duration=2)
    save_reviewed_dependency(
        actor=w.manager, instance=None, predecessor=inputs, successor=prepare, lag=0, dependency_type="FS"
    )
    prepare.refresh_from_db()
    start, due = later(w, inputs, 5)
    if path == "gantt":
        op = {"type": "dates", "ref": str(inputs.pk), "start": start, "end": due}
        apply_gantt(actor=w.manager, project=w.project, token=review(w.manager, w.project, [op])["token"])
    else:
        result = simulate_schedule(
            actor=w.manager, project=w.project, changes={str(inputs.pk): {"start": start, "end": due}}
        )
        apply_schedule(actor=w.manager, project=w.project, token=result["token"])
    prepare.refresh_from_db()
    assert prepare.start_date > due  # moved along after the task it waits for
    assert prepare.source_snapshot["dates_by_project"]


def test_a_step_waits_for_a_project_task_but_not_for_its_own_process_nor_in_a_loop(world):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    inputs = task_for(w.manager, w.project, "Gather inputs", parent=w.delivery, scheduling_mode="MANUAL")
    report = task_for(w.manager, w.project, "Report", parent=w.delivery, scheduling_mode="MANUAL")

    with pytest.raises(ValidationError, match="can only wait to start"):
        depend(w, inputs, prepare, "FF")
    with pytest.raises(ValidationError, match="The process decides the order of its own steps."):
        depend(w, prepare, review_task)
    depend(w, inputs, prepare)
    Project.objects.filter(pk=w.project.pk).update(
        task_workflow={**w.project.task_workflow, "require_dependencies": True}
    )
    with pytest.raises(ValidationError, match="Pending dependency on Gather inputs"):
        work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")

    # Report waits for Review, which comes after Prepare: Prepare can't wait for Report.
    depend(w, review_task, report)
    with pytest.raises(
        ValidationError, match=r"deadlock the process: Report → Prepare.* → Review.* → Report"
    ):
        depend(w, report, prepare)


def test_the_gantt_forecasts_the_steps_a_process_that_plans_no_tasks_has_not_reached(world, actors, client):
    w = world
    xml = definitions(
        "<bpmn:extensionElements>"
        '<govtic:responsibility key="executor" name="Executor" />'
        f'<govtic:responsibility key="reviewer" name="Reviewer" default="{pool()}" />'
        "</bpmn:extensionElements>"
        + chain(
            ("startEvent", "SE-0001"),
            element("userTask", "UT-0002", name="Prepare", govtic__performer="binding:executor"),
            ("task", "TK-0003", {"name": "Wait"}),
            element("userTask", "UT-0004", name="Review", govtic__performer="binding:reviewer"),
            ("endEvent", "EE-0099"),
        )
    )
    other = another(w.process, "BPN")
    available(actors, other, xml)
    instance = begin(w, process=other)
    assert not instance.planned
    [(found, ident, start, end)] = bpms_plan.forecast(w.project)
    assert (found, instance.element_name(ident)) == (instance, "Review")

    client.force_login(w.member)
    response = client.get(reverse("management:project-workspace", args=[w.project.pk, "gantt"]))
    bars = {bar["id"]: bar for bar in response.context["gantt_data"]}
    bar = bars[f"forecast:{instance.pk}:{ident}"]
    assert (bar["start"], bar["end"], bar["url"]) == (start.isoformat(), end.isoformat(), "")
    assert "project-forecast" in bar["custom_class"] and "Review" in bar["name"]


def test_a_step_is_made_to_wait_on_the_dependency_page_and_on_the_gantt(world, client):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    inputs = task_for(w.manager, w.project, "Gather inputs", parent=w.delivery, scheduling_mode="MANUAL")
    url = reverse("management:project-dependency-create", args=[w.project.pk])
    client.force_login(w.manager)
    successors = client.get(url).context["form"].fields["successor"].queryset
    assert {prepare, review_task} <= set(successors)
    response = client.post(
        url, {"dependency_type": "FS", "predecessor": inputs.pk, "successor": prepare.pk, "lag": 0}
    )
    assert response.status_code == 302, response.context["form"].errors
    assert prepare.incoming_dependencies.get().predecessor == inputs

    link = {"type": "dependency", "ref": "link:1", "lag": 0, "dependency_type": "FS"}
    own = link | {"predecessor": str(prepare.pk), "successor": str(review_task.pk)}
    assert "The process decides the order of its own steps." in " ".join(
        review(w.manager, w.project, [own])["conflicts"]
    )
    result = review(
        w.manager, w.project, [link | {"predecessor": str(inputs.pk), "successor": str(review_task.pk)}]
    )
    assert not result["conflicts"]
    apply_gantt(actor=w.manager, project=w.project, token=result["token"])
    assert review_task.incoming_dependencies.get().predecessor == inputs


def test_the_schedule_simulation_offers_the_steps_not_started_yet(world, client):
    w = world
    instance = begin(w)
    prepare, review_task = task_at(instance, "Prepare"), planned(instance, "Review")
    url = reverse("management:project-schedule", args=[w.project.pk])
    client.force_login(w.manager)
    assert {prepare, review_task} <= set(client.get(url).context["form"].fields["task"].queryset)
    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    assert prepare not in set(client.get(url).context["form"].fields["task"].queryset)
    # The creator who no longer manages the project reschedules its tasks, not its process steps.
    inputs = task_for(w.manager, w.project, "Gather inputs", parent=w.delivery, scheduling_mode="MANUAL")
    Project.objects.filter(pk=w.project.pk).update(manager=w.operator)
    offered = set(client.get(url).context["form"].fields["task"].queryset)
    assert inputs in offered and review_task not in offered


def test_the_planned_steps_after_a_step_the_project_dated_follow_it(
    world, django_capture_on_commit_callbacks
):
    w = world
    instance = begin(w)
    prepare = task_at(instance, "Prepare")
    start, due = later(w, prepare, 5)
    with django_capture_on_commit_callbacks(execute=True):
        work.update_task(actor=w.manager, task=prepare, start_date=start, due_date=due)
    assert planned(instance, "Review").start_date == WorkCalendar(w.project).add(due, 1)


def test_persist_calculation_marks_process_step_dates_as_project_planned(world):
    w = world
    instance = begin(w)
    prepare = task_at(instance, "Prepare")
    Task.objects.filter(pk=prepare.pk).update(scheduling_mode="AUTO", working_duration=2)
    prepare.refresh_from_db()
    inputs = task_for(w.manager, w.project, "Predecessor", parent=w.delivery, scheduling_mode="MANUAL")
    Task.objects.filter(pk=inputs.pk).update(start_date=prepare.start_date, due_date=prepare.due_date)
    inputs.refresh_from_db()

    save_reviewed_dependency(
        actor=w.manager, instance=None, predecessor=inputs, successor=prepare, lag=0, dependency_type="FS"
    )
    prepare.refresh_from_db()
    shifted = (prepare.start_date, prepare.due_date)
    assert shifted[0] > inputs.due_date
    assert prepare.source_snapshot.get("dates_by_project") is True

    bpms_plan.reproject(instance.pk, today=shifted[1] + timedelta(days=30))
    prepare.refresh_from_db()
    assert (prepare.start_date, prepare.due_date) == shifted
