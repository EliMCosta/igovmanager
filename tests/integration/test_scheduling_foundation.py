from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.forms.models import model_to_dict
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tests.support.project_workspace import make_project_setup as make_project_setup
from work.gantt_services import apply_gantt, editor_data, simulate_gantt
from work.models import CalendarException, TaskDependency
from work.project_services import ProjectConflict, calculate_schedule, save_dependency, save_resource
from work.scheduling import SchedulePreviewRequired
from work.services import create_task, update_task

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)


def reviewed(function, **kwargs):
    try:
        return function(**kwargs)
    except SchedulePreviewRequired as exc:
        return function(**kwargs, preview_token=exc.preview["token"])


def pair(project_setup):
    actor, project = project_setup
    start = project.planned_start
    start += timedelta(days=(7 - start.weekday()) % 7)
    first = create_task(
        actor=actor,
        project=project,
        title="Predecessor",
        assignee=actor,
        start_date=start,
        due_date=start + timedelta(days=1),
    )
    second = create_task(
        actor=actor,
        project=project,
        title="Successor",
        assignee=actor,
        working_duration=2,
        earliest_start=None,
    )
    return actor, project, first, second


def test_new_project_auto_manual_default_and_missing_conversion_inputs(project_setup):
    actor, project = project_setup
    assert project.default_scheduling_mode == "AUTO"
    task = create_task(actor=actor, project=project, title="Automatic", assignee=actor, working_duration=2)
    assert task.scheduling_mode == "AUTO" and task.start_date and task.due_date
    project.default_scheduling_mode = "MANUAL"
    project.save()
    task = create_task(actor=actor, project=project, title="Unscheduled", assignee=actor)
    assert task.scheduling_mode == "MANUAL" and task.start_date is None
    with pytest.raises(ValidationError, match="duration"):
        update_task(actor=actor, task=task, scheduling_mode="AUTO")


def test_convert_manual_due_only_task_by_supplying_its_start(project_setup):
    actor, project = project_setup
    monday = project.planned_start + timedelta(days=(-project.planned_start.weekday()) % 7)
    friday = monday + timedelta(days=4)
    task = create_task(
        actor=actor,
        project=project,
        assignee=actor,
        title="Due Friday",
        scheduling_mode="MANUAL",
        due_date=friday,
    )
    assert task.start_date is None and task.working_duration is None
    with pytest.raises(ValidationError, match="ordered dates"):
        update_task(actor=actor, task=task, scheduling_mode="AUTO", start_date=friday + timedelta(days=3))
    reviewed(update_task, actor=actor, task=task, scheduling_mode="AUTO", start_date=monday)
    task.refresh_from_db()
    assert (task.scheduling_mode, task.start_date, task.due_date, task.working_duration) == (
        "AUTO",
        monday,
        friday,
        5,
    )


@pytest.mark.parametrize("kind", ["FS", "SS", "FF", "SF"])
@pytest.mark.parametrize("lag", [-2, 0, 2])
def test_persisted_signed_links_are_idempotent(project_setup, kind, lag):
    actor, project, first, second = pair(project_setup)
    dep = reviewed(
        save_dependency, actor=actor, predecessor=first, successor=second, dependency_type=kind, lag=lag
    )
    assert TaskDependency.objects.get(pk=dep.pk).lag == lag
    first.refresh_from_db()
    second.refresh_from_db()
    changes, conflicts, _ = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in (first, second)}, dependencies=[dep], changes={}
    )
    assert not changes and not conflicts


def test_preview_read_only_and_atomic_api_apply(project_setup, client):
    actor, project, first, second = pair(project_setup)
    client.force_login(actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/"
    values = {"predecessor": str(first.pk), "successor": str(second.pk), "lag": 2}
    with CaptureQueriesContext(connection) as queries:
        response = client.post(url, values, content_type="application/json")
    assert response.status_code == 409, response.content
    preview = response.json()["error"]["detail"]
    assert preview["code"] == "schedule_preview_required" and preview["changes"]
    assert not any(q["sql"].lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for q in queries)
    assert not TaskDependency.objects.exists()
    response = client.post(
        url, {**values, "preview_token": preview["token"]}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    second.refresh_from_db()
    assert second.start_date > first.due_date


def test_auto_moves_both_directions_removal_and_manual_stays(project_setup):
    actor, project, first, second = pair(project_setup)
    dep = reviewed(save_dependency, actor=actor, predecessor=first, successor=second, lag=4)
    second.refresh_from_db()
    later = second.start_date
    reviewed(
        save_dependency,
        actor=actor,
        predecessor=first,
        successor=second,
        instance=dep,
        lag=0,
        justification="Shorter",
    )
    second.refresh_from_db()
    assert second.start_date < later
    reviewed(
        save_dependency,
        actor=actor,
        predecessor=first,
        successor=second,
        instance=dep,
        remove=True,
        justification="Independent",
    )
    second.refresh_from_db()
    independent = second.start_date
    second = update_task(actor=actor, task=second, scheduling_mode="MANUAL")
    save_dependency(actor=actor, predecessor=first, successor=second, lag=4)
    second.refresh_from_db()
    assert second.start_date == independent
    assert second.schedule_warnings


def test_stale_and_changed_edit_reject_without_writes(project_setup):
    actor, project, first, second = pair(project_setup)
    with pytest.raises(SchedulePreviewRequired) as caught:
        save_dependency(actor=actor, predecessor=first, successor=second, lag=3)
    token = caught.value.preview["token"]
    with pytest.raises(ProjectConflict):
        save_dependency(actor=actor, predecessor=first, successor=second, lag=2, preview_token=token)
    CalendarException.objects.create(project=project, date=first.start_date, working=False, label="Holiday")
    with pytest.raises(ProjectConflict):
        save_dependency(actor=actor, predecessor=first, successor=second, lag=3, preview_token=token)
    assert not TaskDependency.objects.exists()


def test_calendar_form_and_gantt_match(project_setup):
    actor, project, first, second = pair(project_setup)
    with pytest.raises(SchedulePreviewRequired) as caught:
        save_resource(
            actor=actor,
            project=project,
            kind="calendar",
            values={"date": second.start_date, "working": False, "label": "Holiday"},
        )
    form_preview = caught.value.preview
    gantt = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[
            {
                "type": "calendar",
                "ref": "calendar:new",
                "date": second.start_date.isoformat(),
                "working": False,
                "label": "Holiday",
            }
        ],
    )
    assert not gantt["conflicts"], gantt
    task_change = next(c for c in gantt["changes"] if c["id"] == str(second.pk))
    form_change = next(c for c in form_preview["changes"] if c["id"] == str(second.pk))
    assert task_change["after"]["start"] == form_change["start"]
    apply_gantt(actor=actor, project=project, token=gantt["token"])
    second.refresh_from_db()
    assert second.start_date.isoformat() == form_change["start"]


def test_deadlines_warn_without_changing_approved_target(project_setup):
    actor, project = project_setup
    task = create_task(
        actor=actor,
        project=project,
        title="Late",
        assignee=actor,
        start_date=project.planned_end + timedelta(days=7),
        working_duration=3,
        deadline=project.planned_end,
    )
    target = project.planned_end
    assert task.due_date > target and len(task.schedule_warnings) == 2
    project.refresh_from_db()
    assert project.planned_end == target
    assert project.forecast_finish == task.due_date


def test_conversion_preview_and_html_retains_edit(project_setup, client):
    actor, project, first, second = pair(project_setup)
    second = update_task(actor=actor, task=second, scheduling_mode="MANUAL")
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/tasks/{second.pk}/", {"scheduling_mode": "AUTO"}, content_type="application/json"
    )
    assert response.status_code == 409
    second.refresh_from_db()
    assert second.scheduling_mode == "MANUAL"
    response = client.patch(
        f"/api/v1/tasks/{second.pk}/",
        {"scheduling_mode": "AUTO", "preview_token": response.json()["error"]["detail"]["token"]},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def test_gantt_duration_and_constraint_survive_apply(project_setup):
    actor, project, first, second = pair(project_setup)
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[
            {
                "type": "scheduling",
                "ref": str(second.pk),
                "working_duration": 5,
                "earliest_start": first.start_date.isoformat(),
            }
        ],
    )
    assert not result["conflicts"]
    apply_gantt(actor=actor, project=project, token=result["token"])
    second.refresh_from_db()
    assert second.working_duration == 5 and second.earliest_start == first.start_date


@pytest.mark.locale("en")
def test_start_only_preserves_duration_and_replay_is_stale(project_setup):
    actor, project, first, second = pair(project_setup)
    new_start = first.start_date + timedelta(days=7)
    changed = update_task(actor=actor, task=second, start_date=new_start)
    assert changed.working_duration == 2 and changed.earliest_start == new_start
    assert changed.due_date == new_start + timedelta(days=1)
    changed = update_task(actor=actor, task=changed, scheduling_mode="MANUAL")
    with pytest.raises(SchedulePreviewRequired) as caught:
        update_task(actor=actor, task=changed, scheduling_mode="AUTO")
    assert any("2 working days" in warning for warning in caught.value.preview["warnings"])
    token = caught.value.preview["token"]
    update_task(actor=actor, task=changed, scheduling_mode="AUTO", preview_token=token)
    with pytest.raises(ProjectConflict):
        update_task(actor=actor, task=changed, scheduling_mode="AUTO", preview_token=token)


@pytest.mark.parametrize("structure_type", ["ACTIVITY", "MILESTONE"])
@pytest.mark.parametrize("start_weekday", [0, 4], ids=["monday", "friday"])
def test_html_start_only_recalculates_finish_and_confirms_dependents(
    project_setup, client, structure_type, start_weekday
):
    actor, project = project_setup
    first = create_task(
        actor=actor,
        project=project,
        title="Move via form",
        assignee=actor,
        structure_type=structure_type,
        working_duration=0 if structure_type == "MILESTONE" else 2,
    )
    second = create_task(actor=actor, project=project, title="Dependent", assignee=actor, working_duration=2)
    reviewed(save_dependency, actor=actor, predecessor=first, successor=second, lag=0)
    first.refresh_from_db()
    second.refresh_from_db()
    before = first.start_date, first.due_date, second.start_date
    new_start = first.start_date + timedelta(days=14)
    new_start += timedelta(days=(start_weekday - new_start.weekday()) % 7)
    values = {name: value if value is not None else "" for name, value in model_to_dict(first).items()}
    values.update(project=str(project.pk), parent=str(first.parent_id), start_date=new_start.isoformat())
    client.force_login(actor)
    url = reverse("management:task-edit", args=[first.pk])
    response = client.post(url, values)
    assert response.status_code == 200
    form = response.context["form"]
    assert not form.errors, form.errors
    assert "due_date" not in form.changed_data
    preview = form.schedule_preview
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.start_date, first.due_date, second.start_date) == before
    response = client.post(url, {**values, "preview_token": preview["token"]})
    assert response.status_code == 302, response.content
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.start_date == first.earliest_start == new_start
    assert first.working_duration == (0 if structure_type == "MILESTONE" else 2)
    elapsed_days = 0 if structure_type == "MILESTONE" else 3 if start_weekday == 4 else 1
    assert first.due_date == new_start + timedelta(days=elapsed_days)
    assert second.start_date > first.due_date


@pytest.mark.locale("en")
def test_standalone_automatic_edits_are_rejected_atomically(project_setup, client):
    actor, project = project_setup
    task = create_task(actor=actor, title="Standalone", assignee=actor)
    before = task.updated_at
    with pytest.raises(ValidationError, match="calendar"):
        update_task(actor=actor, task=task, scheduling_mode="AUTO")
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/", {"scheduling_mode": "AUTO"}, content_type="application/json"
    )
    assert response.status_code == 400, response.content
    task.refresh_from_db()
    assert task.scheduling_mode == "MANUAL" and task.updated_at == before
    task = create_task(actor=actor, project=project, title="Automatic", assignee=actor, working_duration=2)
    with pytest.raises(ValidationError, match="calendar"):
        update_task(actor=actor, task=task, project=None, parent=None)
    task.refresh_from_db()
    assert task.project_id == project.pk and task.scheduling_mode == "AUTO"


@pytest.mark.parametrize("sequence", ["edit", "remove", "edit_remove", "remove_recreate"])
def test_gantt_calendar_temporary_reference_survives_ordered_operations(project_setup, sequence):
    actor, project, first, _ = pair(project_setup)
    operation = {
        "type": "calendar",
        "ref": "calendar:new",
        "date": first.start_date.isoformat(),
        "working": False,
        "label": "Holiday",
    }
    remove = {"type": "remove_calendar", "ref": operation["ref"], "justification": "Correction"}
    edit = {**operation, "label": "Renamed", "justification": "Correction"}
    operations = [
        operation,
        *{
            "edit": [edit],
            "remove": [remove],
            "edit_remove": [edit, remove],
            "remove_recreate": [remove, edit],
        }[sequence],
    ]
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=operations,
    )
    assert not result["conflicts"], result
    assert not CalendarException.objects.filter(project=project).exists()
    before = first.start_date
    committed = apply_gantt(actor=actor, project=project, token=result["token"])
    first.refresh_from_db()
    if sequence in {"remove", "edit_remove"}:
        assert not CalendarException.objects.filter(project=project).exists()
        assert first.start_date == before
    else:
        calendar = CalendarException.objects.get(project=project)
        assert calendar.label == "Renamed"
        change = next(c for c in committed["changes"] if c["kind"] == "calendar")
        assert change["id"] == str(calendar.pk) == committed["ids"][operation["ref"]]
        assert first.start_date > before


def test_project_anchor_edit_previews_and_preserves_target(project_setup):
    from work.services import update_project

    actor, project, first, second = pair(project_setup)
    # Dates of an active project move only through change requests; this checks the preview itself.
    type(project).objects.filter(pk=project.pk).update(status="PLANNED")
    project.refresh_from_db()
    target = project.planned_end
    anchor = first.start_date + timedelta(days=7)
    with pytest.raises(SchedulePreviewRequired) as caught:
        update_project(actor=actor, project=project, planned_start=anchor)
    project.refresh_from_db()
    assert project.planned_start < anchor
    update_project(
        actor=actor, project=project, planned_start=anchor, preview_token=caught.value.preview["token"]
    )
    first.refresh_from_db()
    second.refresh_from_db()
    project.refresh_from_db()
    assert first.start_date >= anchor and second.start_date >= anchor
    assert project.planned_end == target


@pytest.mark.parametrize("kind", ["FS", "SS", "FF", "SF"])
def test_reopening_protects_the_correct_event(project_setup, kind):
    from work.services import transition_task

    actor, project, first, second = pair(project_setup)
    project.task_workflow["protect_predecessor_reopening"] = True
    project.save()
    first = transition_task(actor=actor, task=first, action="done")
    second = transition_task(actor=actor, task=second, action="start")
    TaskDependency.objects.create(predecessor=first, successor=second, dependency_type=kind, created_by=actor)
    if kind in {"FS", "SS"}:
        with pytest.raises(ValidationError):
            transition_task(actor=actor, task=first, action="reopen", justification="Correction")
    else:
        transition_task(actor=actor, task=first, action="reopen", justification="Correction")


def test_status_after_recalculation_marks_schedule_dirty(project_setup):
    actor, project, first, second = pair(project_setup)
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[
            {"type": "recalculate", "ref": "schedule"},
            {"type": "transition", "ref": str(first.pk), "action": "start"},
        ],
    )
    assert not result["conflicts"]
    apply_gantt(actor=actor, project=project, token=result["token"])
    project.refresh_from_db()
    assert project.schedule_needs_recalculation


def test_recalculation_without_changes_clears_the_stale_flag(project_setup):
    actor, project, *_ = pair(project_setup)
    type(project).objects.filter(pk=project.pk).update(schedule_needs_recalculation=True)
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[{"type": "recalculate", "ref": "schedule"}],
    )
    assert result["changes"] == [] and not result["conflicts"]
    project.refresh_from_db()
    assert not project.schedule_needs_recalculation
    # The editor continues from the returned version.
    assert result["version"] == editor_data(actor=actor, project=project)["version"]


def test_formal_change_does_not_approve_before_schedule_review(project_setup):
    from work.models import ProjectChange
    from work.project_services import decide_change

    actor, project, first, second = pair(project_setup)
    change = ProjectChange.objects.create(
        project=project,
        title="Move anchor",
        justification="Approved window",
        planned_start=first.start_date + timedelta(days=7),
        # The requester can't decide their own change.
        created_by=get_user_model().objects.create(username="change.requester"),
    )
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(SchedulePreviewRequired) as caught:
            decide_change(actor=actor, change=change, approve=True, justification="Review")
    assert not any(q["sql"].lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for q in queries)
    change.refresh_from_db()
    assert change.state == "PENDING"
    decide_change(
        actor=actor,
        change=change,
        approve=True,
        justification="Review",
        preview_token=caught.value.preview["token"],
    )
    change.refresh_from_db()
    first.refresh_from_db()
    assert change.state == "APPROVED" and first.start_date >= change.planned_start


def test_preview_includes_derived_summary_dates(project_setup):
    actor, project, first, second = pair(project_setup)
    summary = create_task(
        actor=actor, project=project, title="Summary", assignee=actor, structure_type="PACKAGE"
    )
    update_task(actor=actor, task=second, parent=summary)
    summary.refresh_from_db()
    before = summary.due_date
    with pytest.raises(SchedulePreviewRequired) as caught:
        save_dependency(actor=actor, predecessor=first, successor=second, lag=5)
    change = next(c for c in caught.value.preview["changes"] if c["id"] == str(summary.pk))
    assert change["before_end"] == before.isoformat()
    save_dependency(
        actor=actor, predecessor=first, successor=second, lag=5, preview_token=caught.value.preview["token"]
    )
    summary.refresh_from_db()
    second.refresh_from_db()
    assert summary.due_date == second.due_date
    assert summary.due_date.isoformat() == change["end"]


def test_review_expiry_permission_change_and_atomic_rollback(project_setup, monkeypatch):
    import time

    from django.core.exceptions import PermissionDenied

    actor, project, first, second = pair(project_setup)
    with pytest.raises(SchedulePreviewRequired) as caught:
        save_dependency(actor=actor, predecessor=first, successor=second, lag=3)
    values = dict(
        actor=actor, predecessor=first, successor=second, lag=3, preview_token=caught.value.preview["token"]
    )
    expires = time.time() + 3601
    with monkeypatch.context() as patch:
        patch.setattr("django.core.signing.time.time", lambda: expires)
        with pytest.raises(ProjectConflict):
            save_dependency(**values)
    role = actor.role_assignments.get().role
    role.capabilities.remove("portfolio.projects.update")
    with pytest.raises(PermissionDenied):
        save_dependency(**values)
    role.capabilities.add("portfolio.projects.update")
    before_dates = second.start_date, second.due_date
    before_audit = project.activities.count()

    def fail(*args, **kwargs):
        raise RuntimeError("Simulated audit failure")

    with monkeypatch.context() as patch:
        patch.setattr("work.project_services.record", fail)
        with pytest.raises(RuntimeError, match="audit failure"):
            save_dependency(**values)
    second.refresh_from_db()
    assert (second.start_date, second.due_date) == before_dates
    assert not TaskDependency.objects.filter(successor=second).exists()
    assert project.activities.count() == before_audit


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_preview_apply_has_one_winner(project_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections
    from django.utils import translation

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL transaction graph locks")
    actor, project, first, second = pair(project_setup)
    with pytest.raises(SchedulePreviewRequired) as caught:
        save_dependency(actor=actor, predecessor=first, successor=second, lag=3)
    token = caught.value.preview["token"]
    barrier = Barrier(2)
    # The review digest covers translated warnings; threads do not inherit the active language.
    language = translation.get_language()

    def apply():
        close_old_connections()
        translation.activate(language)
        try:
            barrier.wait(timeout=10)
            try:
                save_dependency(actor=actor, predecessor=first, successor=second, lag=3, preview_token=token)
                return "applied"
            except ProjectConflict:
                return "stale"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: apply(), range(2)))
    assert sorted(results) == ["applied", "stale"]
    assert TaskDependency.objects.filter(successor=second).count() == 1


def test_manual_to_auto_with_start_date_preserves_prior_duration_in_service_and_form(project_setup):
    from work.forms import TaskForm
    from work.models import Task

    actor, project = project_setup
    monday = project.planned_start + timedelta(days=(7 - project.planned_start.weekday()) % 7)
    wednesday = monday + timedelta(days=2)  # 3 working days
    task = create_task(
        actor=actor,
        project=project,
        title="Manual span",
        assignee=actor,
        scheduling_mode="MANUAL",
        start_date=monday,
        due_date=wednesday,
    )
    Task.objects.filter(pk=task.pk).update(working_duration=None)
    task.refresh_from_db()
    assert task.working_duration is None

    next_monday = monday + timedelta(days=7)
    next_wednesday = next_monday + timedelta(days=2)
    form_data = {
        **{
            name: "" if value is None else str(value)
            for name, value in model_to_dict(task, fields=TaskForm._meta.fields).items()
        },
        "scheduling_mode": "AUTO",
        "start_date": next_monday.isoformat(),
        "due_date": wednesday.isoformat(),
    }
    form = TaskForm(data=form_data, instance=task, actor=actor)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["due_date"] == next_wednesday

    updated = reviewed(update_task, actor=actor, task=task, scheduling_mode="AUTO", start_date=next_monday)
    assert updated.working_duration == 3
    assert (updated.start_date, updated.due_date) == (next_monday, next_wednesday)
