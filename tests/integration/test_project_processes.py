"""Processes started inside projects: the engine side (start, bindings, project tasks, completion, ending)."""

import re
from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    ModuleConfiguration,
    Notification,
    OrganizationUnit,
    RoleAssignment,
)
from core.module_access import ModuleDisabled
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import run_jobs
from tests.support.institutional_grc import pdf_upload
from tests.support.project_processes import available, begin, model, person, pool
from tests.support.project_processes import world as _fixture_world
from work import services as work
from work.models import (
    ProjectActivity,
    ProjectMember,
    Task,
    TaskChecklistItem,
    TaskFieldDefinition,
    TaskPoolPolicy,
)
from work.permissions import can_view_task, task_queryset_for_user
from work.project_models import CalendarException
from work.project_services import WorkCalendar, move_card
from work.task_workflow import transition_options

actors = _fixture_actors
process = _fixture_process
world = _fixture_world

pytestmark = pytest.mark.django_db


def step_id(instance, name):
    """The id of the step ``name``: approval gives the model's elements their codes."""
    return next(ident for ident, node in instance.deployment.graph["nodes"].items() if node["name"] == name)


def task_at(instance, name):
    tokens = instance.tokens.filter(element_id=step_id(instance, name)).values_list("pk", flat=True)
    return Task.objects.filter(source_object_id__in=[str(pk) for pk in tokens]).latest("created_at")


def finish(actor, task, **values):
    if values:
        Task.objects.filter(pk=task.pk).update(custom_values={**task.custom_values, **values})
    work.transition_task(actor=actor, task=task, target_status="DONE")
    run_jobs()


def test_the_manager_starts_a_process_whose_tasks_land_in_the_project_under_the_delivery(world):
    w = world
    assert not engine.can_start_manually(w.manager, w.process)  # not an operator
    assert list(engine.project_processes(w.manager, w.project)) == [w.process]
    assert engine.can_start_in_project(w.manager, w.process, w.project) == ""
    today = timezone.localdate()
    holiday = WorkCalendar(w.project).add(today, 1)
    CalendarException.objects.create(project=w.project, date=holiday, label="Local holiday")
    instance = begin(w)
    assert (instance.project, instance.project_parent, instance.business_key) == (
        w.project,
        w.delivery,
        "Product X",
    )
    assert instance.responsibilities == {"executor": f"user:{w.member.pk}"}
    task = task_at(instance, "Prepare")
    deadline = WorkCalendar(w.project).add(today, 2)
    assert WorkCalendar.institutional().add(today, 2) < deadline  # the project's holiday counts
    assert (task.project, task.parent, task.assignee, task.unit_id) == (
        w.project,
        w.delivery,
        w.member,
        w.unit.pk,
    )
    assert (task.start_date, task.due_date, task.deadline) == (today, deadline, deadline)
    assert task.source_snapshot["binding"] == "executor"
    assert task.source_snapshot["project"] == str(w.project.pk)
    started = AuditEvent.objects.get(object_id=str(instance.pk), action="WORKFLOW_BPMS_INSTANCE_STARTED")
    assert started.metadata["project"] == str(w.project.pk)
    activity = ProjectActivity.objects.get(project=w.project, event_type="PROCESS_STARTED")
    assert activity.description == "Process Case handling started: Product X"

    # Done through the project's transition, the token goes on; the reviewer's default pool takes the next step.
    finish(w.member, task, notes="Ready")
    review = task_at(instance, "Review")
    assert (review.assignee, review.required_role_id, review.parent) == (None, "BPM_TEST", w.delivery)
    assert "binding" in review.source_snapshot


def test_completion_records_who_performed_the_decision_and_merges_only_template_fields(world):
    w = world
    TaskFieldDefinition.objects.create(project=w.project, key="budget", label="Budget")
    instance = begin(w)
    finish(w.member, task_at(instance, "Prepare"), notes="Ready", budget="1000")
    prepared = instance.tokens.get(element_id=step_id(instance, "Prepare"))
    assert (prepared.performed_by, prepared.outcome) == (w.member, "")
    instance.refresh_from_db()
    assert instance.variables["notes"] == "Ready" and "budget" not in instance.variables
    review = work.claim_task(actor=w.operator, task=task_at(instance, "Review"))
    finish(w.operator, review, verdict="Approve")
    instance.refresh_from_db()
    reviewed = instance.tokens.get(element_id=step_id(instance, "Review"))
    assert (reviewed.performed_by, reviewed.outcome, instance.state) == (w.operator, "Approve", "COMPLETED")


def test_the_retention_purge_keeps_who_performed_the_decision_and_the_projects_tasks(world, settings):
    w = world
    instance = begin(w)
    finish(w.member, task_at(instance, "Prepare"), notes="Ready")
    review = work.claim_task(actor=w.operator, task=task_at(instance, "Review"))
    finish(w.operator, review, verdict="Approve")
    tasks = set(
        Task.objects.filter(project=w.project, source_type=engine.SOURCE).values_list("pk", flat=True)
    )
    m.ProcessInstance.objects.filter(pk=instance.pk).update(
        ended_at=timezone.now() - timedelta(days=settings.BPMS_RETENTION_DAYS + 1)
    )
    engine.purge()
    instance.refresh_from_db()
    reviewed = instance.tokens.get(element_id=step_id(instance, "Review"))
    assert instance.variables == {} and instance.project_id == w.project.pk
    assert (reviewed.performed_by, reviewed.outcome) == (w.operator, "Approve")
    assert set(
        Task.objects.filter(project=w.project, source_type=engine.SOURCE).values_list("pk", flat=True)
    ) == (tasks)
    assert len(tasks) == 2


REFUSALS = {
    "a plain member": lambda w: ({"actor": w.member}, PermissionDenied, "Only the project manager"),
    "a suspended process": lambda w: (
        m.ITProcess.objects.filter(pk=w.process.pk).update(lifecycle="SUSPENDED") and {},
        ValidationError,
        "Only an active process",
    ),
    "a version not available": lambda w: (
        m.ProcessDeployment.objects.update(project_use=False) and {},
        ValidationError,
        "isn't available for projects",
    ),
    "a paused project": lambda w: (
        type(w.project).objects.filter(pk=w.project.pk).update(status="PAUSED") and {},
        ValidationError,
        "planned or active projects",
    ),
    "no reference": lambda w: ({"business_key": "  "}, ValidationError, "Give the reference"),
    "no delivery": lambda w: ({"parent": None}, ValidationError, "Choose the project delivery"),
    "a cancelled delivery": lambda w: (
        Task.objects.filter(pk=w.delivery.pk).update(status="CANCELLED", closed_at=timezone.now()) and {},
        ValidationError,
        "Choose an open delivery",
    ),
    "no executor": lambda w: ({"responsibilities": {}}, ValidationError, "Choose who performs “Executor”"),
    "an executor off the team": lambda w: (
        {"responsibilities": {"executor": f"user:{w.owner.pk}"}},
        ValidationError,
        "Choose someone of the project team",
    ),
    "an unknown responsibility": lambda w: (
        {"responsibilities": {"executor": f"user:{w.member.pk}", "boss": pool()}},
        ValidationError,
        "declares no responsibility “boss”",
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_a_start_in_a_project_is_refused(world, case):
    w = world
    options, error, message = REFUSALS[case](w)
    actor = options.pop("actor", w.manager)
    options = {
        "business_key": "Product X",
        "parent": w.delivery,
        "responsibilities": {"executor": f"user:{w.member.pk}"},
        **options,
    }
    with pytest.raises(error, match=message):
        engine.start_in_project(actor, w.process, w.project, **options)
    assert not w.project.process_instances.exists()


def test_a_process_of_another_unit_line_is_not_offered(world, user_factory):
    w = world
    sibling = OrganizationUnit.objects.create(code="SIB", name="Sibling")
    m.ITProcess.objects.filter(pk=w.process.pk).update(unit=sibling)
    w.process.refresh_from_db()
    assert list(engine.project_processes(w.manager, w.project)) == []
    with pytest.raises(ValidationError, match="doesn't serve the unit"):
        begin(w)


@pytest.mark.parametrize("fixed", ["owner", "unit"])
def test_fixed_performers_and_units_must_be_in_the_project_team(world, actors, fixed):
    w = world
    elsewhere = OrganizationUnit.objects.create(code="SUB", name="Sub unit", parent=w.unit)
    if fixed == "owner":
        options = {"prepare": "owner"}
        message = "Add .* to the project team before starting this process."
    else:
        RoleAssignment.objects.create(user=w.operator, role_id="BPM_TEST", unit=elsewhere)
        options = {"prepare": f"user:{w.operator.pk}", "govtic__unit": str(elsewhere.pk)}
        message = "Sub unit: add a member of that unit to the project team before starting it."
    other = another(w.process, "BPX")
    available(actors, other, model(w.template, **options))
    with pytest.raises(ValidationError, match=message):
        begin(w, process=other)


def test_the_same_start_key_returns_the_first_instance(world):
    w = world
    first = begin(w, start_key="form-1")
    assert begin(w, start_key="form-1") == first
    assert w.project.process_instances.count() == 1


def test_a_responsibility_takes_its_default_its_holder_or_opens_an_incident(world):
    w = world
    instance = begin(
        w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": f"user:{w.operator.pk}"}
    )
    finish(w.member, task_at(instance, "Prepare"))
    assert task_at(instance, "Review").assignee == w.operator  # given, not the default pool

    # Outside projects the operator's start sets them too.
    alone = engine.start(w.owner, w.process, responsibilities={"executor": f"user:{w.owner.pk}"})
    m.ProcessInstance.objects.filter(pk=alone.pk).update(responsibilities={})  # as if unset
    run_jobs()
    incident = alone.incidents.get()
    assert (incident.kind, incident.message) == (
        "EXPRESSION",
        "No one was set for Executor: set who performs it, then Retry.",
    )
    with pytest.raises(ValidationError, match="Choose who performs “Executor”"):
        engine.start(w.owner, w.process)


COMPLETION_REFUSALS = {
    # who tries, on which step, refused with what; then what lets the step's assignee complete it
    "someone else than the assignee": (
        "manager",
        "Prepare",
        "Only the person this step is assigned to can complete it.",
        lambda w, task: Task.objects.filter(pk=task.pk).update(custom_values={"notes": "Ready"}) and "member",
    ),
    "a required field left empty": (
        "member",
        "Prepare",
        "Fill in the required fields before completing: Notes.",
        lambda w, task: Task.objects.filter(pk=task.pk).update(custom_values={"notes": "Ready"}) and "member",
    ),
    "no decision": (
        "operator",
        "Review",
        "Choose Verdict before completing this step.",
        lambda w, task: Task.objects.filter(pk=task.pk).update(
            custom_values={"notes": "Ready", "verdict": "Adjust"}
        )
        and "operator",
    ),
}


@pytest.mark.parametrize("case", COMPLETION_REFUSALS)
def test_completing_a_step_is_refused_on_the_page_and_the_board_until_it_is_ready(world, case):
    w = world
    who, step, message, fix = COMPLETION_REFUSALS[case]
    TaskFieldDefinition.objects.filter(template=w.template, key="notes").update(required=True)
    instance = begin(
        w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": f"user:{w.operator.pk}"}
    )
    if step == "Review":
        finish(w.member, task_at(instance, "Prepare"), notes="Ready")
    task = task_at(instance, step)
    refused(getattr(w, who), task, "DONE", message)  # transition_task, move_card and the board's options
    finish(getattr(w, fix(w, task)), Task.objects.get(pk=task.pk))
    assert Task.objects.get(pk=task.pk).status == "DONE"
    if step == "Review":
        assert instance.tokens.get(element_id=step_id(instance, "Review")).outcome == "Adjust"


def test_the_engine_moving_a_step_as_its_process_is_not_held_to_its_assignee(world):
    w = world
    task = task_at(begin(w), "Prepare")
    moved = work.transition_task(
        actor=w.owner, task=task, action="done", justification="Closed by the process.", authorized=True
    )
    assert (moved.status, moved.assignee) == ("DONE", w.member)


def test_whoever_performed_a_step_to_keep_apart_is_refused_by_an_incident(world):
    w = world
    same = f"user:{w.member.pk}"
    instance = begin(w, responsibilities={"executor": same, "reviewer": same})
    finish(w.member, task_at(instance, "Prepare"))
    incident = instance.incidents.get()
    assert incident.message == (
        "This step must be performed by someone other than who performed Prepare: set another person, then Retry."
    )
    assert not instance.tokens.filter(element_id=step_id(instance, "Review"), wait="TASK").exists()


def test_a_task_whose_assignee_left_the_team_waits_in_an_incident(world):
    w = world
    instance = engine.start_in_project(
        w.manager,
        w.process,
        w.project,
        business_key="Product X",
        parent=w.delivery,
        responsibilities={"executor": f"user:{w.member.pk}"},
    )
    # The team now keeps a bound person; the engine still checks, should they leave by another way.
    leaving = ProjectMember.objects.filter(project=w.project, user=w.member)
    leaving._raw_delete(leaving.db)
    run_jobs()
    assert instance.incidents.get().message == (
        "The person this task goes to isn't on the project team: add them to it, then Retry."
    )


def test_terminating_a_projects_processes_closes_every_open_task(world):
    w = world
    waiting = begin(w)
    stuck = begin(w, business_key="Product Y")
    token = stuck.tokens.get(element_id=step_id(stuck, "Prepare"))
    engine._incident(token, engine.Kind.INTERNAL, "Failed while waiting")  # its task stays open
    ended = engine.terminate_for_project(w.project, w.manager, reason="Project cancelled")
    assert {instance.pk for instance in ended} == {waiting.pk, stuck.pk}
    for instance in (waiting, stuck):
        instance.refresh_from_db()
        assert instance.state == "TERMINATED"
        assert task_at(instance, "Prepare").status == "CANCELLED"
    assert not stuck.incidents.filter(state="OPEN").exists()


def test_the_manager_changes_who_performs_and_the_open_tasks_follow(world):
    w = world
    instance = begin(w)
    with pytest.raises(PermissionDenied):
        engine.change_responsibility(w.member, instance, key="executor", value=f"user:{w.operator.pk}")
    with pytest.raises(ValidationError, match="Choose someone of the project team"):
        engine.change_responsibility(w.manager, instance, key="executor", value=f"user:{w.owner.pk}")
    engine.change_responsibility(w.manager, instance, key="executor", value=f"user:{w.operator.pk}")
    task = task_at(instance, "Prepare")
    assert (task.assignee, task.status) == (w.operator, "TODO")
    instance.refresh_from_db()
    assert instance.responsibilities["executor"] == f"user:{w.operator.pk}"
    event = AuditEvent.objects.get(object_id=str(instance.pk), action="WORKFLOW_BPMS_RESPONSIBILITY_CHANGED")
    assert event.metadata["responsibility"] == "executor"

    engine.change_responsibility(w.owner, instance, key="executor", value=pool())  # an operator, a pool
    task.refresh_from_db()
    assert (task.assignee, task.required_role_id) == (None, "BPM_TEST")


def test_the_manager_cancels_reads_the_data_and_hears_of_incidents_but_does_not_retry(world):
    w = world
    instance = begin(
        w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": f"user:{w.member.pk}"}
    )
    finish(w.member, task_at(instance, "Prepare"))
    incident = instance.incidents.get()
    notice = Notification.objects.get(recipient=w.manager)
    assert notice.message == "A process in your project stopped and its operators were told."
    assert Notification.objects.filter(recipient=w.owner, message=incident.message).exists()
    assert engine.can_read_data(w.manager, instance) and engine.can_read_data(w.owner, instance)
    assert not engine.can_read_data(w.member, instance)
    with pytest.raises(PermissionDenied):
        engine.retry(w.manager, incident)
    with pytest.raises(PermissionDenied):
        engine.cancel(w.member, instance, reason="Not needed")
    engine.cancel(w.manager, instance, reason="Not needed")
    instance.refresh_from_db()
    assert instance.state == "TERMINATED"


def test_a_start_key_of_another_start_is_refused(world):
    w = world
    first = begin(w, start_key="form-1")
    m.ProcessInstance.objects.filter(pk=first.pk).update(project=None)  # the key's start was elsewhere
    with pytest.raises(ValidationError, match="belongs to another start"):
        begin(w, start_key="form-1")


def test_a_task_of_a_project_that_starts_later_counts_its_due_from_the_project_start(world):
    w = world
    later = timezone.localdate() + timedelta(days=10)
    type(w.project).objects.filter(pk=w.project.pk).update(planned_start=later)
    w.project.refresh_from_db()
    task = task_at(begin(w), "Prepare")
    deadline = WorkCalendar(w.project).add(later, 2)
    assert (task.start_date, task.due_date, task.deadline) == (later, deadline, deadline)


def test_setting_the_same_holder_again_changes_nothing(world):
    w = world
    instance = begin(w)
    task = work.transition_task(
        actor=w.member, task=task_at(instance, "Prepare"), target_status="IN_PROGRESS"
    )
    engine.change_responsibility(w.manager, instance, key="executor", value=f"user:{w.member.pk}")
    task.refresh_from_db()
    assert (task.assignee, task.status) == (w.member, "IN_PROGRESS")
    assert not AuditEvent.objects.filter(action="WORKFLOW_BPMS_RESPONSIBILITY_CHANGED").exists()


def test_cancelling_needs_a_reason(world):
    w = world
    instance = begin(w)
    with pytest.raises(ValidationError, match="Please state a justification."):
        engine.cancel(w.manager, instance, reason="  ")
    instance.refresh_from_db()
    assert instance.state == "RUNNING"


# The gate on a process step's moves, who assigns it, and who sees it (P1-T5) ---------------------------------


def codes_role(code, *codes):
    access = AccessRole.objects.create(code=code, name=code)
    access.capabilities.add(*Capability.objects.filter(code__in=codes))
    return access


TEAM_READ = ("portfolio.projects.read", "management.tasks.read")
CLAIM = (*TEAM_READ, "management.tasks.execute", "management.tasks.assign")


def claimers(w, user_factory):
    """A pool of people who carry out and take on tasks but manage none; ``helper`` is on the team."""
    access = codes_role("CLAIMER", *CLAIM)
    TaskPoolPolicy.objects.create(
        unit=w.unit, self_claim_enabled=True, configured_by=w.owner, required_role=access
    )
    helper = person(user_factory, access, w.unit)
    ProjectMember.objects.create(project=w.project, user=helper, unit=w.unit, added_by=w.manager)
    return f"role:{access.id}", helper


def refused(actor, task, target, message):
    """``target`` is refused with ``message`` on the task page, on the board and in the board's options."""
    task = Task.objects.get(pk=task.pk)
    with pytest.raises(ValidationError, match=re.escape(message)):
        work.transition_task(actor=actor, task=task, target_status=target, justification="Try")
    with pytest.raises(ValidationError, match=re.escape(message)):
        move_card(
            actor=actor,
            task=task,
            version=task.updated_at.isoformat(),
            target_status=target,
            justification="Try",
        )
    option = next(o for o in transition_options(actor, task) if o["target_status"] == target)
    assert not option["allowed"] and message in option["reason"]


def test_a_step_no_longer_waiting_for_its_task_is_neither_started_nor_finished(world):
    w = world
    instance = begin(w)
    task = task_at(instance, "Prepare")
    engine._incident(
        instance.tokens.get(element_id=step_id(instance, "Prepare")), engine.Kind.INTERNAL, "Broke"
    )
    message = "This process step is not waiting for this task any more."
    refused(w.member, task, "DONE", message)
    refused(w.member, task, "IN_PROGRESS", message)
    assert (
        work.transition_task(actor=w.member, task=task, target_status="BLOCKED", justification="Wait").status
        == "BLOCKED"
    )


def test_the_checklist_blocks_a_step_even_with_a_legacy_project_policy(world):
    w = world
    w.project.task_workflow["require_checklist"] = False
    w.project.save(update_fields=["task_workflow"])
    task = task_at(begin(w), "Prepare")
    item = TaskChecklistItem.objects.create(task=task, title="Check the inputs")
    refused(w.member, task, "DONE", "Complete all items in the checklist.")
    TaskChecklistItem.objects.filter(pk=item.pk).update(completed_at=timezone.now(), completed_by=w.member)
    assert work.transition_task(actor=w.member, task=task, target_status="DONE").status == "DONE"


def test_whoever_performed_a_step_to_keep_apart_neither_takes_on_is_given_nor_completes_it(
    world, user_factory
):
    w = world
    pool_of, _helper = claimers(w, user_factory)
    RoleAssignment.objects.create(user=w.member, role=AccessRole.objects.get(code="CLAIMER"), unit=w.unit)
    instance = begin(w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": pool_of})
    finish(w.member, task_at(instance, "Prepare"))
    review = task_at(instance, "Review")
    message = "Someone other than who performed Prepare must perform this step."
    with pytest.raises(ValidationError, match=message):
        work.claim_task(actor=w.member, task=review)
    with pytest.raises(ValidationError, match=message):
        work.assign_task(actor=w.manager, task=review, assignee=w.member)
    with pytest.raises(ValidationError, match=message):
        engine.change_responsibility(w.manager, instance, key="reviewer", value=f"user:{w.member.pk}")
    assert Task.objects.get(pk=review.pk).assignee is None
    Task.objects.filter(pk=review.pk).update(assignee=w.member, custom_values={"verdict": "Approve"})
    refused(w.member, review, "DONE", "Someone other than who performed Prepare must complete this step.")


def test_only_the_project_manager_or_an_operator_assigns_a_project_step(world, user_factory):
    w = world
    pool_of, helper = claimers(w, user_factory)
    instance = begin(w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": pool_of})
    finish(w.member, task_at(instance, "Prepare"))
    review = task_at(instance, "Review")
    with pytest.raises(PermissionDenied, match="Only the project manager or the process operators"):
        work.assign_task(actor=w.member, task=review, assignee=helper)  # manages tasks, not the project
    assert work.assign_task(actor=w.manager, task=review, assignee=helper).assignee == helper
    work.return_task_to_pool(actor=w.manager, task=review, justification="Someone else")
    assert work.assign_task(actor=w.operator, task=review, assignee=helper).assignee == helper
    work.return_task_to_pool(actor=w.operator, task=review, justification="Someone else")
    assert work.claim_task(actor=helper, task=review).assignee == helper  # a self-claim from the pool
    stranger = person(
        user_factory, AccessRole.objects.get(code="CLAIMER"), w.unit
    )  # of the pool, off the team
    with pytest.raises(ValidationError, match="part of the project team"):
        work.assign_task(actor=w.manager, task=review, assignee=stranger)


def test_the_assignee_returns_a_pooled_step_and_a_board_move_back_to_do_empties_it(world, user_factory):
    w = world
    pool_of, helper = claimers(w, user_factory)
    instance = begin(w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": pool_of})
    finish(w.member, task_at(instance, "Prepare"))
    review = work.claim_task(actor=helper, task=task_at(instance, "Review"))
    review = work.transition_task(actor=helper, task=review, target_status="IN_PROGRESS")
    moved = move_card(
        actor=helper,
        task=review,
        version=review.updated_at.isoformat(),
        target_status="TODO",
        justification="Can't",
    )
    assert (moved.status, moved.assignee_id, moved.claimed_at) == ("TODO", None, None)
    review = work.claim_task(actor=helper, task=review)
    review = work.transition_task(actor=helper, task=review, target_status="IN_PROGRESS")
    review = work.return_task_to_pool(actor=helper, task=review, justification="Still can't")
    assert (review.status, review.assignee_id) == ("TODO", None)

    for status in ("WAITING", "BLOCKED"):
        review = work.claim_task(actor=helper, task=review)
        review = work.transition_task(actor=helper, task=review, target_status="IN_PROGRESS")
        review = work.transition_task(actor=helper, task=review, target_status=status, justification="Hold")
        moved = move_card(
            actor=helper,
            task=review,
            version=review.updated_at.isoformat(),
            target_status="TODO",
            justification="Back from hold",
        )
        assert (moved.status, moved.assignee_id, moved.claimed_at) == ("TODO", None, None)

        review = work.claim_task(actor=helper, task=moved)
        review = work.transition_task(actor=helper, task=review, target_status="IN_PROGRESS")
        review = work.transition_task(
            actor=helper, task=review, target_status=status, justification="Hold again"
        )
        review = work.return_task_to_pool(actor=w.manager, task=review, justification="Manager return")
        assert (review.status, review.assignee_id) == ("TODO", None)

    # A step its process gives to someone goes back through the manager's change of who performs it.
    prepare = task_at(begin(w, business_key="Product Y"), "Prepare")
    prepare = work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    refused(w.manager, prepare, "TODO", "This step is assigned by its process; ask the project manager")
    for status in ("WAITING", "BLOCKED"):
        held = work.transition_task(actor=w.member, task=prepare, target_status=status, justification="Hold")
        refused(w.manager, held, "TODO", "Change this task in the source module.")
        prepare = work.transition_task(actor=w.member, task=held, target_status="IN_PROGRESS")


def test_a_step_asking_for_evidence_finishes_with_the_file_sent_with_it(world, actors, client):
    w = world
    other = another(w.process, "BPX")
    available(actors, other, model(w.template, govtic__evidenceRequired="true"))
    task = task_at(begin(w, process=other), "Prepare")
    refused(w.member, task, "DONE", "Attach the evidence before completing this step.")
    client.force_login(w.member)
    response = client.post(
        reverse("management:task-transition", args=[task.pk, "done"]), {"evidence": pdf_upload()}
    )
    assert response.status_code == 302
    task.refresh_from_db()
    assert task.status == "DONE" and task.attachments.exists()


def test_the_project_team_sees_the_process_tasks_but_a_process_reader_off_the_team_does_not(
    world, user_factory
):
    w = world
    task = task_at(begin(w), "Prepare")
    viewer = person(user_factory, codes_role("TEAM_VIEWER", *TEAM_READ), w.unit)
    ProjectMember.objects.create(project=w.project, user=viewer, unit=w.unit, added_by=w.manager)
    outsider = person(user_factory, AccessRole.objects.get(code="TEAM_VIEWER"), w.unit)
    reader = person(
        user_factory, codes_role("PROCESS_READER", *TEAM_READ, "portfolio.processes.read"), w.unit
    )
    for user, sees in ((viewer, True), (w.manager, True), (outsider, False), (reader, False)):
        assert can_view_task(user, task) is sees, user
        assert task_queryset_for_user(user).filter(pk=task.pk).exists() is sees, user


def test_a_board_of_process_cards_reads_a_bounded_number_of_queries_per_card(world, client):
    w = world
    client.force_login(w.member)
    url = reverse("management:project-workspace", args=[w.project.pk, "kanban"])

    def board():
        with CaptureQueriesContext(connection) as queries:
            assert client.get(url).status_code == 200
        steps = [q for q in queries.captured_queries if 'FROM "governance_processtoken"' in q["sql"]]
        return len(queries), len(steps)

    begin(w)
    one, steps = board()
    for key in ("Product Y", "Product Z", "Product W"):
        begin(w, business_key=key)
    four, more_steps = board()
    assert (steps, more_steps) == (1, 4)  # one step read per card, whatever statuses it is asked about
    # Each start adds two cards, its first step and the second it planned; measured: 9 a card, about 4 of them
    # the gate's.
    assert four - one <= 3 * 2 * 9, (one, four)


def test_a_process_step_in_a_project_is_finished_or_put_on_hold_here(world):
    w = world
    task = task_at(begin(w), "Prepare")
    with pytest.raises(ValidationError, match="source module"):
        work.transition_task(actor=w.manager, task=task, target_status="CANCELLED", justification="No")
    task = work.transition_task(actor=w.member, task=task, target_status="IN_PROGRESS")
    task = work.transition_task(actor=w.member, task=task, target_status="WAITING", justification="Input")
    with pytest.raises(ValidationError, match="source module"):
        work.transition_task(
            actor=w.manager, task=task, target_status="TODO", justification="Only from in progress"
        )
    task = work.transition_task(actor=w.member, task=task, target_status="DONE")
    assert task.status == "DONE"
    with pytest.raises(ValidationError, match="source module"):
        work.transition_task(actor=w.manager, task=task, target_status="IN_PROGRESS", justification="Reopen")


# The project lifecycle with running processes ------------------------------------------------


def test_a_running_process_blocks_completing_the_project_with_a_link_to_it(world):
    w = world
    instance = begin(w)
    issues = [issue for issue in work.project_close_issues(w.project) if "still running" in issue]
    assert [(str(issue), issue.url) for issue in issues] == [
        ("Process Case handling · Product X is still running.", engine.instance_url(instance))
    ]
    with pytest.raises(ValidationError, match="Process Case handling · Product X is still running."):
        work.transition_project(actor=w.manager, project=w.project, target_status="COMPLETED")
    instance.refresh_from_db()
    assert instance.state == "RUNNING"  # never cancelled on its own


def test_cancelling_the_project_ends_its_processes_and_their_tasks(world):
    w = world
    waiting = begin(w)
    stuck = begin(w, business_key="Product Y")
    token = stuck.tokens.get(element_id=step_id(stuck, "Prepare"))
    engine._incident(token, engine.Kind.INTERNAL, "Failed while waiting")  # its task stays open
    with pytest.raises(ValidationError, match="Process Case handling · Product X is still running."):
        work.transition_project(
            actor=w.manager, project=w.project, target_status="CANCELLED", justification="Dropped"
        )
    project = work.transition_project(
        actor=w.manager,
        project=w.project,
        target_status="CANCELLED",
        justification="Dropped",
        cancel_open_tasks=True,
    )
    assert project.status == "CANCELLED"
    for instance in (waiting, stuck):
        instance.refresh_from_db()
        assert instance.state == "TERMINATED"
        assert task_at(instance, "Prepare").status == "CANCELLED"


def test_a_failure_while_cancelling_the_project_keeps_its_processes_running(world):
    w = world
    instance = begin(w)
    other = work.create_task(
        actor=w.manager, title="Survey", project=w.project, parent=w.delivery, assignee=w.manager
    )
    Task.objects.filter(pk=other.pk).update(source_managed=True, source_type="governance.risktreatmentaction")
    with pytest.raises(ValidationError, match="Close these tasks in their source module first: Survey."):
        work.transition_project(
            actor=w.manager,
            project=w.project,
            target_status="CANCELLED",
            justification="Dropped",
            cancel_open_tasks=True,
        )
    instance.refresh_from_db()
    assert instance.state == "RUNNING"
    assert task_at(instance, "Prepare").status == "TODO"


def test_the_cancel_confirmation_lists_the_processes_it_ends(world, client):
    w = world
    begin(w)
    client.force_login(w.manager)
    page = client.get(reverse("management:project-edit", args=[w.project.pk])).content.decode()
    assert "These running processes will be cancelled with the project: Case handling · Product X." in page
    assert "Effects already applied by these processes are not undone." in page
    assert 'name="cancel_open_tasks"' in page
    assert "managed by another module" not in page
    assert "Also cancel the 2 open tasks with this reason" in page  # its step and the one it planned

    # A process with no open task (its step's task closed by hand) is still cancelled with the project.
    Task.objects.filter(project=w.project, source_type=engine.SOURCE).update(status="DONE")
    page = client.get(reverse("management:project-edit", args=[w.project.pk])).content.decode()
    assert "Also cancel these processes with this reason" in page


def test_a_member_bound_to_a_step_of_a_running_process_stays_on_the_team(world):
    w = world
    instance = begin(
        w, responsibilities={"executor": f"user:{w.member.pk}", "reviewer": f"user:{w.operator.pk}"}
    )
    membership = ProjectMember.objects.get(project=w.project, user=w.operator)
    # The step they perform is planned already: its task is theirs, before the binding is even read.
    with pytest.raises(ValidationError, match="Reassign open tasks before removing the member."):
        work.remove_project_member(actor=w.manager, member=membership)
    engine.cancel(w.manager, instance, reason="Not needed")
    work.remove_project_member(actor=w.manager, member=membership)  # nothing binds them any more
    assert not ProjectMember.objects.filter(pk=membership.pk).exists()


def test_the_only_representative_of_a_process_steps_unit_stays_on_the_team(world, actors, user_factory):
    w = world
    elsewhere = OrganizationUnit.objects.create(code="SUB", name="Sub unit", parent=w.unit)
    RoleAssignment.objects.create(user=w.operator, role_id="BPM_TEST", unit=elsewhere)
    delegate = person(user_factory, AccessRole.objects.get(pk="BPM_TEST"), elsewhere)
    membership = ProjectMember.objects.create(
        project=w.project, user=delegate, unit=elsewhere, added_by=w.manager
    )
    other = another(w.process, "BPX")
    available(
        actors, other, model(w.template, prepare=f"user:{w.operator.pk}", govtic__unit=str(elsewhere.pk))
    )
    begin(w, process=other)
    with pytest.raises(ValidationError, match="keep a representative in the team"):
        work.remove_project_member(actor=w.manager, member=membership)


def test_a_project_field_cannot_take_the_key_of_an_open_process_step(world):
    w = world
    begin(w)
    with pytest.raises(ValidationError, match="This key is used by the process step (Prepare|Review)"):
        TaskFieldDefinition(project=w.project, key="notes", label="Notes").full_clean()
    TaskFieldDefinition(project=w.project, key="budget", label="Budget").full_clean()


def review_and_accept(w):
    """Prepare product (the executor) → Review product (the reviewer, apart from who prepared; approve or
    adjust) → adjust goes back to Prepare product, approve goes on to Accept product (whoever started, apart
    from who prepared, with evidence) → end."""
    responsibilities = (
        "<bpmn:extensionElements>"
        '<govtic:responsibility key="executor" name="Executor" />'
        f'<govtic:responsibility key="reviewer" name="Reviewer" default="{pool()}" />'
        "</bpmn:extensionElements>"
    )
    template = str(w.template.pk)
    return definitions(
        responsibilities
        + chain(
            ("startEvent", "SE-0001"),
            ("exclusiveGateway", "GX-0002"),
            element(
                "userTask",
                "UT-0003",
                name="Prepare product",
                govtic__performer="binding:executor",
                govtic__template=template,
            ),
            element(
                "userTask",
                "UT-0004",
                name="Review product",
                govtic__performer="binding:reviewer",
                govtic__template=template,
                govtic__separateFrom="UT-0003",
                govtic__decision="verdict",
            ),
            element("exclusiveGateway", "GX-0005", default="SF-00050006"),
            element(
                "userTask",
                "UT-0006",
                name="Accept product",
                govtic__performer="starter",
                govtic__template=template,
                govtic__separateFrom="UT-0003",
                govtic__evidenceRequired="true",
            ),
            ("endEvent", "EE-0099"),
        )
        + flow("SF-0007", "GX-0005", "GX-0002", "verdict == 'Adjust'")
    )


def test_review_and_accept_a_product_in_a_project_end_to_end(world, actors, client):
    w = world
    rap = another(w.process, "RAP")
    available(actors, rap, review_and_accept(w))
    assert rap in engine.project_processes(w.manager, w.project)
    instance = begin(w, process=rap)

    # The executor prepares; the reviewer, from the pool, asks for adjustments.
    first = task_at(instance, "Prepare product")
    assert (first.assignee, first.title) == (w.member, "Prepare product · Product X")
    finish(w.member, first, notes="Draft")
    review = work.claim_task(actor=w.operator, task=task_at(instance, "Review product"))
    finish(w.operator, review, verdict="Adjust")

    # Back to the executor, as a new task that says it is the second time.
    again = task_at(instance, "Prepare product")
    assert again.pk != first.pk and (again.assignee, again.status) == (w.member, "TODO")
    assert again.title == "Prepare product · Product X (2nd time)"
    # The same task in the project's list, Kanban and Gantt, and on the instance page.
    client.force_login(w.manager)
    link = reverse("management:task-detail", args=[again.pk])
    for view in ("work", "kanban"):
        page = client.get(reverse("management:project-workspace", args=[w.project.pk, view]))
        assert link in page.content.decode(), view
    gantt = client.get(reverse("management:project-workspace", args=[w.project.pk, "gantt"]))
    assert str(again.pk) in {str(row["id"]) for row in gantt.context["gantt_data"]}
    detail = client.get(reverse("management:process-instance-detail", args=[instance.pk]))
    assert link in detail.content.decode()

    finish(w.member, again, notes="Final")
    review = work.claim_task(actor=w.operator, task=task_at(instance, "Review product"))
    assert review.title == "Review product · Product X (2nd time)"
    finish(w.operator, review, verdict="Approve")

    # Whoever started accepts, someone other than who prepared, with the evidence sent with Done.
    accept = task_at(instance, "Accept product")
    assert accept.assignee == w.manager
    refused(w.manager, accept, "DONE", "Attach the evidence before completing this step.")
    response = client.post(
        reverse("management:task-transition", args=[accept.pk, "done"]), {"evidence": pdf_upload()}
    )
    assert response.status_code == 302
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    history = [
        (instance.element_name(token.element_id), token.performed_by, token.outcome)
        for token in instance.tokens.filter(performed_by__isnull=False).order_by("created_at", "pk")
    ]
    assert history == [
        ("Prepare product", w.member, ""),
        ("Review product", w.operator, "Adjust"),
        ("Prepare product", w.member, ""),
        ("Review product", w.operator, "Approve"),
        ("Accept product", w.manager, ""),
    ]

    # Two runs in the same project, told apart by their references.
    second = begin(w, process=rap, business_key="Product Y")
    assert task_at(second, "Prepare product").title == "Prepare product · Product Y"
    assert sorted(w.project.process_instances.filter(process=rap).values_list("business_key", flat=True)) == [
        "Product X",
        "Product Y",
    ]

    # A project of a sibling unit, which the same manager runs, is outside the process unit line.
    ops = OrganizationUnit.objects.create(code="OPS", name="Operations")
    RoleAssignment.objects.create(user=w.manager, role=AccessRole.objects.get(code="PM"), unit=ops)
    sibling = work.create_project(
        actor=w.manager,
        code="PRJ-2",
        title="Operations rollout",
        description="Roll the product out in operations",
        manager=w.manager,
        unit=ops,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=90),
        approach="TRADITIONAL",
    )
    assert rap not in engine.project_processes(w.manager, sibling)
    with pytest.raises(ValidationError, match="doesn't serve the unit of this project"):
        engine.start_in_project(w.manager, rap, sibling, business_key="Product Z")


def test_a_step_reached_again_says_which_time_it_is():
    assert [engine._nth_time(n) for n in (2, 3, 4, 11, 12, 13, 21, 22, 101, 112)] == [
        f"({n} time)" for n in ("2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st", "112th")
    ]
    with translation.override("pt-br"):
        assert engine._nth_time(2) == "(2ª vez)"
    with translation.override("es"):
        assert engine._nth_time(3) == "(3.ª vez)"


def _together(*calls):
    """``calls`` run at once on their own database connections; what each returned or raised."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    barrier = Barrier(len(calls))

    def run(call):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return call()
            except (ValidationError, PermissionDenied) as exc:
                return exc
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(run, calls))


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_two_starts_with_the_same_start_key_at_once_make_one_instance(world):
    w = world

    def start():
        return engine.start_in_project(
            w.manager,
            w.process,
            w.project,
            business_key="Product X",
            parent=w.delivery,
            responsibilities={"executor": f"user:{w.member.pk}"},
            start_key="form-1",
        ).pk

    first, second = _together(start, start)
    assert first == second
    assert w.process.instances.filter(start_key="form-1").count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_cancelling_the_project_while_a_step_signals_its_process_does_not_deadlock(world):
    """The project cancel (graph → project → instances) and the step's signal job (graph → instance) take
    the graph lock first, so they queue instead of deadlocking."""
    w = world
    instance = begin(w)
    prepare = task_at(instance, "Prepare")
    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")

    def cancel():
        return work.transition_project(
            actor=w.manager,
            project=type(w.project).objects.get(pk=w.project.pk),
            target_status="CANCELLED",
            justification="Dropped",
            cancel_open_tasks=True,
        )

    def complete():
        work.transition_task(actor=w.member, task=Task.objects.get(pk=prepare.pk), target_status="DONE")
        run_jobs()

    _together(cancel, complete)  # a deadlock (OperationalError) would raise here
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "TERMINATED"
    assert (
        not Task.objects.filter(project=w.project, source_type=engine.SOURCE)
        .exclude(status__in=["DONE", "CANCELLED"])
        .exists()
    )


@pytest.mark.postgres
def test_cancelling_the_project_locks_the_graph_before_its_instances(world):
    from tests.support.lock_order import GRAPH_LOCK, advisory, requested_in_order, row_lock

    w = world
    begin(w)
    with requested_in_order(
        advisory(GRAPH_LOCK), row_lock("governance_processinstance"), "instance row locked before the graph"
    ):
        work.transition_project(
            actor=w.manager,
            project=w.project,
            target_status="CANCELLED",
            justification="Dropped",
            cancel_open_tasks=True,
        )


def test_no_process_starts_in_a_project_while_the_processes_module_is_off(world, client):
    """As record flows (start_in_context): the page, its tab and the service refuse (G04)."""
    w = world
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    with pytest.raises(ModuleDisabled):
        begin(w)
    client.force_login(w.manager)
    start = reverse("management:project-process-start", args=[w.project.pk])
    response = client.post(
        start,
        {
            "business_key": "Product Y",
            "parent": w.delivery.pk,
            "resp_executor": f"user:{w.member.pk}",
            "resp_reviewer": pool(),
            "start_key": "k1",
        },
    )
    assert response.status_code == 403
    assert client.get(reverse("management:project-processes", args=[w.project.pk])).status_code == 403
    assert not w.project.process_instances.exists()
