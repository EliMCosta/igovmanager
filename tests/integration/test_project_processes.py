"""Processes started inside projects: the engine side (start, bindings, project tasks, completion, ending)."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    CapabilityCode,
    Notification,
    OrganizationUnit,
    RoleAssignment,
)
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import adopt, run_jobs
from tests.support.planning_helpers import plan_execution
from work import services as work
from work.models import (
    ProjectActivity,
    ProjectMember,
    Task,
    TaskFieldDefinition,
    TaskPoolPolicy,
    TaskTemplate,
)
from work.project_models import CalendarException
from work.project_services import WorkCalendar

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


def pool():
    return f"role:{AccessRole.objects.get(pk='BPM_TEST').id}"


def model(template, *, prepare="binding:executor", **extra):
    """Prepare (the executor, due in two working days) → Review (the reviewer, someone other than who
    prepared, the verdict its decision) → end."""
    responsibilities = (
        "<bpmn:extensionElements>"
        '<govtic:responsibility key="executor" name="Executor" />'
        f'<govtic:responsibility key="reviewer" name="Reviewer" default="{pool()}" />'
        "</bpmn:extensionElements>"
    )
    return definitions(
        responsibilities
        + chain(
            ("startEvent", "SE-0001"),
            element(
                "userTask",
                "UT-0002",
                name="Prepare",
                govtic__performer=prepare,
                govtic__template=str(template.pk),
                govtic__dueIn="P2D",
                **extra,
            ),
            element(
                "userTask",
                "UT-0003",
                name="Review",
                govtic__performer="binding:reviewer",
                govtic__template=str(template.pk),
                govtic__separateFrom="UT-0002",
                govtic__decision="verdict",
            ),
            ("endEvent", "EE-0099"),
        )
    )


def role(code, *capabilities):
    access = AccessRole.objects.create(code=code, name=code)
    codes = {code for capability in capabilities for code in granular_codes_for_capability(capability)}
    access.capabilities.add(*Capability.objects.filter(code__in=codes))
    return access


def person(user_factory, access, unit):
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=access, unit=unit)
    return user


def available(actors, process, xml):
    deployment = adopt(actors, process, xml)
    m.ProcessDeployment.objects.filter(pk=deployment.pk).update(project_use=True)
    return deployment


@pytest.fixture
def world(actors, process, unit, user_factory):
    owner, operator = actors
    TaskPoolPolicy.objects.create(
        unit=unit,
        self_claim_enabled=True,
        configured_by=owner,
        required_role=AccessRole.objects.get(pk="BPM_TEST"),
    )
    template = TaskTemplate.objects.create(name="Product review")
    TaskFieldDefinition.objects.create(template=template, key="notes", label="Notes")
    TaskFieldDefinition.objects.create(
        template=template, key="verdict", label="Verdict", field_type="CHOICE", options="Approve\nAdjust"
    )
    available(actors, process, model(template))
    # The manager runs projects and their tasks but does not operate processes.
    manager = person(
        user_factory, role("PM", CapabilityCode.PROJECTS_MANAGE, CapabilityCode.TASKS_MANAGE), unit
    )
    member = person(user_factory, role("DOER", CapabilityCode.TASKS_MANAGE), unit)
    today = timezone.localdate()
    project = work.create_project(
        actor=manager,
        code="PRJ-1",
        title="Rollout",
        description="Roll the product out",
        manager=manager,
        unit=unit,
        planned_start=today - timedelta(days=30),
        planned_end=today + timedelta(days=365),
        approach="TRADITIONAL",
    )
    for user in (member, operator):
        ProjectMember.objects.create(project=project, user=user, unit=unit, added_by=manager)
    plan_execution(project=project)
    project = work.transition_project(actor=manager, project=project, target_status="ACTIVE")
    delivery = project.tasks.get(structure_type="PACKAGE")
    return SimpleNamespace(
        owner=owner,
        operator=operator,
        manager=manager,
        member=member,
        project=project,
        delivery=delivery,
        process=process,
        template=template,
        unit=unit,
    )


def begin(w, **options):
    options = {
        "business_key": "Product X",
        "parent": w.delivery,
        "responsibilities": {"executor": f"user:{w.member.pk}"},
        **options,
    }
    instance = engine.start_in_project(w.manager, options.pop("process", w.process), w.project, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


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
    ProjectMember.objects.get(project=w.project, user=w.member).delete()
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


def test_only_the_project_manager_reads_the_data_not_the_projects_creator(world):
    w = world
    instance = begin(w)
    type(w.project).objects.filter(pk=w.project.pk).update(
        manager=w.member
    )  # the creator no longer manages it
    instance = m.ProcessInstance.objects.get(pk=instance.pk)
    assert engine.can_read_data(w.member, instance)
    assert not engine.can_read_data(w.manager, instance)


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
