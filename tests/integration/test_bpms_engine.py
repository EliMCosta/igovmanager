from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.jobs import handlers
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
    UserIdentity,
)
from governance import models as m
from governance.services import bpm
from governance.services import bpms_engine as engine
from governance.services.portfolio import retirement_blockers
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import planned_critical, release_version, run_stage
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import acting, adopt, implement, new_task, record_event, run_jobs, timer
from tests.support.planning_helpers import plan_execution
from work import services as work
from work.models import Task, TaskFieldDefinition, TaskTemplate
from work.project_services import WorkCalendar

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

ERRORS = '<bpmn:error id="ERR-0901" errorCode="REFUSED" /><bpmn:error id="ERR-0902" errorCode="OTHER" />'


def deploy(actors, process, *parts):
    return adopt(actors, process, definitions("".join(parts), root=ERRORS))


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def token(instance, element_id):
    return instance.tokens.get(element_id=element_id)


def planned_only(instance):
    """No token took a task on: a list of steps keeps the task it planned for each step at its start."""
    sources = Task.objects.filter(source_type=engine.SOURCE).values_list("source_object_id", flat=True)
    return set(sources) == {str(instance.pk)}


def task_at(instance, element_id):
    return Task.objects.get(
        source_type="governance.processtoken",
        source_object_id__in=[
            str(pk) for pk in instance.tokens.filter(element_id=element_id).values_list("pk", flat=True)
        ],
        status__in=["TODO", "IN_PROGRESS"],
    )


def complete(actor, instance, element_id):
    work.transition_task(actor=actor, task=task_at(instance, element_id), action="done")
    run_jobs()
    instance.refresh_from_db()


def error_end(ident, error):
    return element(
        "endEvent", ident, f'<bpmn:errorEventDefinition id="ED_{ident[-4:]}" errorRef="{error}" />'
    )


def user_task(ident, performer="owner", inner="", **attributes):
    return element("userTask", ident, inner, govtic__performer=performer, **attributes)


def audit_actions(instance):
    return set(
        AuditEvent.objects.filter(
            object_type="governance.processinstance", object_id=str(instance.pk)
        ).values_list("action", flat=True)
    )


def test_a_generic_task_passes_through_and_a_path_without_flows_ends_implicitly(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0101"), ("parallelGateway", "GP-0104"), ("task", "T-0102"), ("task", "T-0103")
        ),
        element("endEvent", "EE-0105"),
        flow("SF-0106", "GP-0104", "EE-0105"),
    )
    instance = begin(owner, process, business_key="CASE-1")
    assert (instance.state, instance.end_element, instance.business_key) == ("COMPLETED", "T-0103", "CASE-1")
    assert instance.ended_at and instance.started_by == owner and instance.unit == process.unit
    passed = token(instance, "T-0102")
    assert (passed.state, passed.via_flow) == ("DONE", "SF-01040102")
    assert passed.entered_at == passed.left_at
    assert token(instance, "T-0103").state == "DONE"
    assert {"WORKFLOW_BPMS_INSTANCE_STARTED", "WORKFLOW_BPMS_INSTANCE_COMPLETED"} <= audit_actions(instance)


def test_user_and_manual_tasks_reach_their_performers_and_completion_merges_variables(
    actors, process, user_factory
):
    from work.models import TaskPoolPolicy

    owner, starter = actors
    # A person of the unit line who carries out tasks in the task unit, as a user performer must be.
    clerk = user_factory(role=Role.GOVERNANCE_MANAGER, unit=process.unit)
    role = AccessRole.objects.get(pk="BPM_TEST")
    # Adoption needs the pools the process gives tasks to open.
    for requirement in ({"required_role": role}, {"required_capability_id": "portfolio.processes.update"}):
        TaskPoolPolicy.objects.create(
            unit=process.unit, self_claim_enabled=True, configured_by=owner, **requirement
        )
    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="risk", label="Risk")
    branches = {
        "UT-0111": user_task(
            "UT-0111",
            "starter",
            "<bpmn:documentation>Check the request</bpmn:documentation><bpmn:extensionElements>"
            '<govtic:preset name="risk" value="High" /></bpmn:extensionElements>',
            name="Check",
            govtic__template=str(template.pk),
            govtic__dueIn="P2D",
        ),
        "UT-0112": user_task("UT-0112", "owner"),
        "UT-0113": user_task("UT-0113", f"user:{clerk.pk}", name="Clerk work"),
        "UT-0114": user_task("UT-0114", f"role:{role.id}"),
        "UT-0115": user_task("UT-0115", "capability:portfolio.processes.update"),
        "UT-0116": user_task("UT-0116", "=assignee"),
        "MT-0117": element(
            "manualTask",
            "MT-0117",
            "<bpmn:documentation>Sign the paper form</bpmn:documentation>",
            govtic__performer="owner",
            name="Sign",
        ),
    }
    deploy(
        actors,
        process,
        element("startEvent", "SE-0118"),
        element("parallelGateway", "GP-0119"),
        flow("SF-0120", "SE-0118", "GP-0119"),
        *branches.values(),
        *(flow(f"SF-0{121 + n}", "GP-0119", ident) for n, ident in enumerate(branches)),
        element("endEvent", "EE-0130"),
        flow("SF-0131", "GP-0119", "EE-0130"),
    )
    instance = begin(starter, process, variables={"assignee": clerk.pk}, is_test=True)
    assert instance.state == "RUNNING"
    tasks = {ident: task_at(instance, ident) for ident in branches}
    assert {ident: t.assignee_id for ident, t in tasks.items()} == {
        "UT-0111": starter.pk,
        "UT-0112": owner.pk,
        "UT-0113": clerk.pk,
        "UT-0114": None,
        "UT-0115": None,
        "UT-0116": clerk.pk,
        "MT-0117": owner.pk,
    }
    assert tasks["UT-0114"].required_role_id == "BPM_TEST"
    assert tasks["UT-0115"].required_capability_id == "portfolio.processes.update"
    check = tasks["UT-0111"]
    assert (check.title, check.description, check.template, check.custom_values) == (
        "Test · Check",
        "Check the request",
        template,
        {"risk": "High"},
    )
    assert check.due_date == WorkCalendar.institutional().add(timezone.localdate(), 2)
    assert check.unit_id == process.unit_id and check.source_url.endswith(f"/instances/{instance.pk}/")
    assert tasks["UT-0112"].title == f"Test · {process.code}.UT-0112"
    assert tasks["MT-0117"].description == "Confirm when done outside the platform.\n\nSign the paper form"
    clerk_token = token(instance, "UT-0113")
    assert (clerk_token.state, clerk_token.wait) == ("WAITING", "TASK")
    assert Notification.objects.filter(
        recipient=clerk, dedup_key=f"bpms-task:{clerk_token.pk}:{clerk.pk}"
    ).exists()
    # The role's pool is open: its members who may take the task on are told, as a pilot's real performers.
    pool = Notification.objects.filter(dedup_key__startswith=f"bpms-task:{token(instance, 'UT-0114').pk}:")
    assert {notice.recipient for notice in pool} == {owner, starter}

    complete(starter, instance, "UT-0111")
    assert token(instance, "UT-0111").state == "DONE"
    assert instance.variables == {"assignee": clerk.pk, "risk": "High"}
    assert instance.state == "RUNNING"


OUTSIDE_THE_LINE = "This user isn't an active person of this process's units."
CANNOT_CARRY_OUT = (
    "The person this task goes to can't carry out tasks in {unit}: grant them that right, then Retry."
)


@pytest.mark.parametrize(
    ("who", "refusal"),
    [
        ("unit", None),
        ("global role", None),
        ("below", CANNOT_CARRY_OUT),
        ("sibling unit", OUTSIDE_THE_LINE),
        ("no role", OUTSIDE_THE_LINE),
        ("inactive", OUTSIDE_THE_LINE),
        ("technical account", OUTSIDE_THE_LINE),
    ],
)
def test_an_expression_performer_must_be_an_active_person_of_the_unit_line_who_carries_out_its_tasks(
    actors, process, user_factory, unit, other_unit, who, refusal
):
    """A person of the unit line, as a notice's recipient; and who carries out tasks in the task unit (here the
    process unit), as completing the task requires: a role below it does not reach it."""
    below = OrganizationUnit.objects.create(code="LOW", name="Below", parent=unit)
    place = {"below": below, "sibling unit": other_unit, "global role": None}.get(who, unit)
    person = user_factory(role=None if who == "no role" else Role.GOVERNANCE_MANAGER, unit=place)
    get_user_model().objects.filter(pk=person.pk).update(is_active=who != "inactive")
    UserIdentity.objects.filter(user=person).update(technical_account=who == "technical account")
    deploy(actors, process, ONE_TASK.replace('"owner"', '"=who"'))
    instance = begin(actors[0], process, variables={"who": person.pk})
    if refusal is None:
        assert instance.state == "RUNNING" and not instance.incidents.exists()
        assert task_at(instance, "UT-0262").assignee_id == person.pk
    else:
        incident = instance.incidents.get()
        assert (incident.kind, incident.element_id) == ("EXPRESSION", "UT-0262")
        assert incident.message == refusal.format(unit=unit)
        assert not Task.objects.filter(source_type="governance.processtoken").exists()


def test_a_user_performer_outside_the_unit_line_opens_an_expression_incident(
    actors, process, user_factory, other_unit
):
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=process.unit)
    deploy(actors, process, ONE_TASK.replace('"owner"', f'"user:{outsider.pk}"'))
    # Approval took a person who carries out tasks in the unit; their role moved to a sibling unit since.
    RoleAssignment.objects.filter(user=outsider).update(unit=other_unit)
    incident = begin(actors[0], process).incidents.get()
    assert (incident.kind, incident.message) == (
        "EXPRESSION",
        "This user isn't an active person of this process's units.",
    )
    assert not Task.objects.filter(assignee=outsider).exists()


def test_a_task_for_someone_who_cannot_carry_out_tasks_in_its_unit_waits_in_an_incident(
    actors, process, user_factory, unit, client
):
    """A request of a unit below the process unit starts a process whose first task is the requester's, the
    starter's, in the process unit, where they carry out no tasks: the step stops with an incident instead of
    giving them a task they could not open. Its message names the unit and the fix, never the person: readers
    read it and the audit trail keeps it; the details, for the operators, name them. Once they may, Retry."""
    from core.forms import person_label

    below = OrganizationUnit.objects.create(code="LOW", name="Below", parent=unit)
    requester = user_factory(role=Role.GOVERNANCE_MANAGER, unit=below)
    then = (("userTask", "UT-0802", {"govtic__performer": "starter"}),)
    adopt(actors, process, record_event("work.task", "created", then=then))
    with acting(requester):
        Task.objects.create(unit=below, assignee=requester, title="Access request")
    run_jobs()
    instance = process.instances.get()
    incident = instance.incidents.get()
    assert (instance.started_by, incident.kind, incident.element_id) == (requester, "EXPRESSION", "UT-0802")
    assert incident.message == CANNOT_CARRY_OUT.format(unit=unit)
    assert incident.details == {"performer": person_label(requester)}
    assert not Task.objects.filter(source_type=engine.SOURCE).exists()
    url = reverse("management:process-instance-detail", args=[instance.pk])
    for viewer, shown in ((actors[0], True), (user_factory(role=Role.VIEWER, unit=unit), False)):
        client.force_login(viewer)
        page = client.get(url).content.decode()
        assert (
            escape(incident.message) in page and (f"Performer: {person_label(requester)}<" in page) is shown
        )

    RoleAssignment.objects.create(user=requester, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    engine.retry(actors[0], incident)
    run_jobs()
    assert task_at(instance, "UT-0802").assignee == requester


@pytest.mark.parametrize("performer", ["owner", "starter"])
def test_a_task_for_an_owner_or_a_starter_no_longer_active_waits_in_an_incident(
    actors, process, unit, performer
):
    """Starter and owner performers name a person without the check a user or an expression gets: a deactivated
    one (such as the owner a service account's, timer's or message's start falls back to) is refused as one
    without the right is, an incident about the performer (not about the case data) naming them to operators."""
    from core.forms import person_label

    owner, starter = actors
    gone = owner if performer == "owner" else starter
    deploy(actors, process, ONE_TASK.replace('"owner"', f'"{performer}"'))
    instance = engine.start(starter, process)
    get_user_model().objects.filter(pk=gone.pk).update(is_active=False)
    run_jobs()
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id) == ("EXPRESSION", "UT-0262")
    assert (incident.message, incident.details) == (
        "The person responsible must be active.",
        {"performer": person_label(gone)},
    )
    assert not Task.objects.filter(source_type=engine.SOURCE).exists()


def test_a_performer_expression_that_is_no_id_opens_an_expression_incident(actors, process):
    deploy(actors, process, ONE_TASK.replace('"owner"', '"=who"'))
    incident = begin(actors[0], process, variables={"who": "Ana"}).incidents.get()
    assert (incident.kind, incident.message) == ("EXPRESSION", "No active user has this id.")


def test_a_task_whose_unit_left_the_unit_line_opens_an_expression_incident(actors, process, unit, other_unit):
    other_unit.parent = unit  # below the process unit: in its line when the model is approved
    other_unit.save()
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0261"),
            ("userTask", "UT-0262", {"govtic__performer": "owner", "govtic__unit": str(other_unit.pk)}),
            ("endEvent", "EE-0263"),
        ),
    )
    OrganizationUnit.objects.filter(pk=other_unit.pk).update(parent=None)  # units move after approval
    instance = begin(actors[0], process)
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id) == ("EXPRESSION", "UT-0262")
    assert incident.message == "This task's unit is no longer in the process's units."
    assert not Task.objects.filter(source_type="governance.processtoken").exists()
    assert token(instance, "UT-0262").wait == "INCIDENT"


def test_a_unit_id_in_capitals_is_still_a_unit_of_the_line(actors, process, unit, other_unit):
    other_unit.parent = unit
    other_unit.save()
    # The owner carries out tasks there too, as the person a task goes to must.
    RoleAssignment.objects.create(user=actors[0], role_id="BPM_TEST", unit=other_unit)
    task = ("userTask", "UT-0262", {"govtic__performer": "owner", "govtic__unit": str(other_unit.pk).upper()})
    deploy(actors, process, chain(("startEvent", "SE-0261"), task, ("endEvent", "EE-0263")))
    instance = begin(actors[0], process)
    assert not instance.incidents.exists()
    assert task_at(instance, "UT-0262").unit_id == other_unit.pk


def test_a_done_task_never_writes_a_reserved_variable(actors, process):
    """Approval refuses a template field named like a reserved variable; one added afterwards is still not
    merged into the variables when the task is done."""
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="risk", label="Risk")
    deploy(actors, process, ONE_TASK.replace('"owner"', f'"owner" govtic:template="{template.pk}"'))
    for key in ("record", "starter", "business_key"):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key)
    instance = begin(owner, process, business_key="K1")
    task = task_at(instance, "UT-0262")
    work.update_task(actor=owner, task=task, custom_values={"risk": "High", "record": "a", "starter": "b"})
    assert task_at(instance, "UT-0262").custom_values == {"risk": "High", "record": "a", "starter": "b"}
    complete(owner, instance, "UT-0262")
    assert instance.state == "COMPLETED" and instance.variables == {"risk": "High"}


def test_an_exclusive_gateway_takes_the_first_true_flow_or_its_default(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0131"),
        element("exclusiveGateway", "GX-0132"),
        element("exclusiveGateway", "GX-0133", default="SF-0139"),
        element("exclusiveGateway", "GX-0134"),
        *(element("endEvent", ident) for ident in ("EE-0135", "EE-0136", "EE-0137", "EE-0138")),
        flow("SF-0140", "SE-0131", "GX-0132"),
        flow("SF-0141", "GX-0132", "GX-0133"),
        flow("SF-0142", "GX-0133", "EE-0135", "amount &gt; 10"),
        flow("SF-0143", "GX-0133", "GX-0134", "amount &gt; 5"),
        flow("SF-0139", "GX-0133", "EE-0138"),
        flow("SF-0144", "GX-0134", "EE-0136", "urgent"),
        flow("SF-0145", "GX-0134", "EE-0137", "not urgent and amount &gt; 6"),
    )
    assert begin(owner, process, variables={"amount": 20}).end_element == "EE-0135"
    assert begin(owner, process, variables={"amount": 1}).end_element == "EE-0138"
    assert begin(owner, process, variables={"amount": 7, "urgent": True}).end_element == "EE-0136"
    merged = begin(owner, process, variables={"amount": 9}).tokens.get(element_id="GX-0132")
    assert merged.state == "DONE"

    stuck = begin(owner, process, variables={"amount": 6})
    incident = stuck.incidents.get()
    assert (incident.kind, incident.element_id, incident.state) == ("NO_PATH", "GX-0134", "OPEN")
    assert (token(stuck, "GX-0134").state, token(stuck, "GX-0134").wait) == ("WAITING", "INCIDENT")
    assert stuck.state == "RUNNING"
    assert Notification.objects.filter(
        recipient=owner, dedup_key=f"bpms-incident:{incident.pk}:{owner.pk}"
    ).exists()

    broken = begin(owner, process, variables={"amount": "many"})
    incident = broken.incidents.get()
    assert (incident.kind, incident.element_id) == ("EXPRESSION", "GX-0133")
    assert "ordered" in incident.message


def test_parallel_fork_and_join_wait_for_every_incoming_flow(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0151"),
        element("parallelGateway", "GP-0152"),
        element("task", "T-0153"),
        element("task", "T-0154"),
        user_task("UT-0155"),
        element("exclusiveGateway", "GX-0156"),
        element("parallelGateway", "GP-0157"),
        element("endEvent", "EE-0158"),
        flow("SF-0159", "SE-0151", "GP-0152"),
        flow("SF-0160", "GP-0152", "T-0153"),
        flow("SF-0161", "GP-0152", "T-0154"),
        flow("SF-0162", "GP-0152", "UT-0155"),
        flow("SF-0163", "T-0153", "GX-0156"),
        flow("SF-0164", "T-0154", "GX-0156"),
        flow("SF-0165", "GX-0156", "GP-0157"),
        flow("SF-0166", "UT-0155", "GP-0157"),
        flow("SF-0167", "GP-0157", "EE-0158"),
    )
    instance = begin(owner, process)
    waiting = instance.tokens.filter(element_id="GP-0157")
    # Two tokens arrived on the same flow: they cannot join each other.
    assert list(waiting.values_list("state", "wait", "via_flow")) == [("WAITING", "JOIN", "SF-0165")] * 2
    complete(owner, instance, "UT-0155")
    assert token(instance, "EE-0158").state == "DONE"
    assert sorted(waiting.values_list("state", "wait")) == [("DONE", ""), ("DONE", ""), ("WAITING", "JOIN")]
    # The extra token waits for the next round, so the instance does not end.
    assert instance.state == "RUNNING"


def test_conditional_flows_leave_an_activity_together_or_by_its_default(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0171"),
        element("task", "T-0172", default="SF-0177"),
        *(element("endEvent", ident) for ident in ("EE-0173", "EE-0174", "EE-0175")),
        flow("SF-0176", "SE-0171", "T-0172"),
        flow("SF-0178", "T-0172", "EE-0173", "a"),
        flow("SF-0179", "T-0172", "EE-0174", "b"),
        flow("SF-0177", "T-0172", "EE-0175"),
    )
    both = begin(owner, process, variables={"a": True, "b": True})
    assert both.state == "COMPLETED"
    assert set(both.tokens.filter(element_id__startswith="EE").values_list("element_id", flat=True)) == {
        "EE-0173",
        "EE-0174",
    }
    neither = begin(owner, process, variables={"a": False})
    assert list(neither.tokens.filter(element_id__startswith="EE").values_list("element_id", flat=True)) == [
        "EE-0175"
    ]


def test_a_subprocess_completes_when_its_scope_empties(actors, process):
    owner = actors[0]
    inner = chain(
        ("startEvent", "SE-0182"),
        ("userTask", "UT-0183", {"govtic__performer": "owner"}),
        ("endEvent", "EE-0184"),
    )
    deploy(
        actors,
        process,
        chain(("startEvent", "SE-0181"), element("subProcess", "SP-0185", inner), ("endEvent", "EE-0186")),
    )
    instance = begin(owner, process)
    host = token(instance, "SP-0185")
    assert (host.state, host.wait) == ("WAITING", "SCOPE")
    assert token(instance, "UT-0183").scope == host
    complete(owner, instance, "UT-0183")
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0186")
    assert token(instance, "SP-0185").state == "DONE"


def test_an_error_end_is_caught_by_a_boundary_of_its_subprocess_which_cancels_the_scope(actors, process):
    owner = actors[0]
    inner = (
        element("startEvent", "SE-0201")
        + element("parallelGateway", "GP-0202")
        + user_task("UT-0203")
        + element("exclusiveGateway", "GX-0204", default="SF-0209")
        + error_end("EE-0205", "ERR-0901")
        + error_end("EE-0206", "ERR-0902")
        + flow("SF-0207", "SE-0201", "GP-0202")
        + flow("SF-0208", "GP-0202", "UT-0203")
        + flow("SF-0210", "GP-0202", "GX-0204")
        + flow("SF-0211", "GX-0204", "EE-0205", "code == 'refused'")
        + flow("SF-0209", "GX-0204", "EE-0206")
    )
    deploy(
        actors,
        process,
        element("startEvent", "SE-0212"),
        element("subProcess", "SP-0213", inner),
        element(
            "boundaryEvent",
            "BE-0214",
            '<bpmn:errorEventDefinition id="ED_0214" errorRef="ERR-0901" />',
            attachedToRef="SP-0213",
        ),
        element(
            "boundaryEvent", "BE-0215", '<bpmn:errorEventDefinition id="ED_0215" />', attachedToRef="SP-0213"
        ),
        *(element("endEvent", ident) for ident in ("EE-0216", "EE-0217", "EE-0218")),
        flow("SF-0219", "SE-0212", "SP-0213"),
        flow("SF-0220", "SP-0213", "EE-0216"),
        flow("SF-0221", "BE-0214", "EE-0217"),
        flow("SF-0222", "BE-0215", "EE-0218"),
    )
    refused = begin(owner, process, variables={"code": "refused"})
    assert (refused.state, refused.end_element) == ("COMPLETED", "EE-0217")
    assert token(refused, "SP-0213").state == "CANCELLED"
    assert token(refused, "UT-0203").state == "CANCELLED"
    assert Task.objects.get(source_object_id=str(token(refused, "UT-0203").pk)).status == "CANCELLED"
    assert not refused.incidents.exists()

    other = begin(owner, process, variables={"code": "late"})
    assert (other.state, other.end_element) == ("COMPLETED", "EE-0218")


def test_an_unhandled_error_fails_the_instance(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0231"),
        element("parallelGateway", "GP-0232"),
        user_task("UT-0233"),
        error_end("EE-0234", "ERR-0901"),
        flow("SF-0235", "SE-0231", "GP-0232"),
        flow("SF-0236", "GP-0232", "UT-0233"),
        flow("SF-0237", "GP-0232", "EE-0234"),
    )
    instance = begin(owner, process)
    assert (instance.state, instance.error_code) == ("FAILED", "REFUSED")
    assert instance.ended_at
    assert token(instance, "UT-0233").state == "CANCELLED"
    assert not instance.tokens.filter(state__in=["ACTIVE", "WAITING"]).exists()
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id) == ("UNHANDLED_ERROR", "EE-0234")
    assert Notification.objects.filter(
        recipient=owner, dedup_key=f"bpms-incident:{incident.pk}:{owner.pk}"
    ).exists()


def test_a_loop_stops_after_a_thousand_steps_with_an_incident(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0241"),
        element("exclusiveGateway", "GX-0242"),
        element("task", "T-0243"),
        element("exclusiveGateway", "GX-0244", default="SF-0248"),
        element("endEvent", "EE-0245"),
        flow("SF-0246", "SE-0241", "GX-0242"),
        flow("SF-0247", "GX-0242", "T-0243"),
        flow("SF-0249", "T-0243", "GX-0244"),
        flow("SF-0250", "GX-0244", "GX-0242", "true"),
        flow("SF-0248", "GX-0244", "EE-0245"),
    )
    instance = begin(owner, process)
    incident = instance.incidents.get()
    assert incident.kind == "LOOP" and incident.token.wait == "INCIDENT"
    assert instance.state == "RUNNING"
    assert instance.tokens.count() == 1001


ONE_TASK = chain(
    ("startEvent", "SE-0261"),
    ("userTask", "UT-0262", {"govtic__performer": "owner"}),
    ("endEvent", "EE-0263"),
)


def test_start_blockers_follow_the_lifecycle_and_test_starts_use_the_pilot(actors, process):
    owner = actors[0]
    assert engine.start_blocker(process, is_test=False) == "This process has no executable version in force."
    cycle, _delivery = implement(actors, process, definitions(ONE_TASK))
    pilot = m.ProcessDeployment.objects.get(revision=cycle.selected)
    assert engine.pilot_deployment(process) == pilot and engine.live_deployment(process) is None
    assert engine.start_blocker(process, is_test=True) == ""
    assert engine.start(owner, process, is_test=True).deployment == pilot
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.PLANNED)
    process.refresh_from_db()
    assert engine.start_blocker(process, is_test=True) == ""
    assert (
        engine.start_blocker(process, is_test=False)
        == "A planned process starts only test instances of its pilot version."
    )
    for lifecycle in ("SUSPENDED", "RETIRING", "RETIRED"):
        process.lifecycle = lifecycle
        assert engine.start_blocker(process, is_test=True) == (
            "A suspended or retiring process starts no new instances."
        )
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    with pytest.raises(ValidationError, match="starts no new instances"):
        engine.start(owner, process, is_test=True)


def test_a_critical_pilot_needs_its_version_deployed_on_a_test_stage(actors, process, unit, settings):
    settings.RELEASE_CALLBACK_BASE_URL = ""
    owner, reviewer = actors
    cycle = planned_critical(actors, process, unit, xml=definitions(ONE_TASK))
    assert (
        engine.start_blocker(process, is_test=True)
        == "A planned process starts only test instances of its pilot version."
    )
    version = m.ItemVersion.objects.get(process_revision=cycle.selected)
    (pilot, _production), _change = release_version(owner, reviewer, process, version)
    run_stage(owner, pilot, "Pilot accepted")
    assert engine.start_blocker(process, is_test=True) == ""
    assert engine.pilot_deployment(process).revision == cycle.selected


def test_running_instances_keep_their_deployment_and_block_retirement(actors, process):
    owner, reviewer = actors
    first = deploy(actors, process, ONE_TASK)
    running = begin(owner, process)
    assert engine.start(owner, process, is_test=True).deployment == first  # no pilot: the live one
    assert "process instances still running" in retirement_blockers(process)

    cycle = process.bpm_cycles.get()
    bpm.transition(
        reviewer, cycle, "verify", evidence="Case register", version=cycle.version, outcome="EFFECTIVE"
    )
    second_xml = definitions(ONE_TASK.replace('id="UT-0262"', 'id="UT-0262" name="Review"'))
    cycle, delivery = implement(actors, process, second_xml)
    second = m.ProcessDeployment.objects.get(revision=cycle.selected)
    assert engine.start(owner, process, is_test=True).deployment == second
    assert engine.start(owner, process).deployment == first
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=owner, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=owner, task=task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(owner, cycle, "adopt", evidence="Version 2", version=cycle.version)
    assert engine.start(owner, process).deployment == second
    complete(owner, running, "UT-0262")
    assert (running.deployment, running.state) == (first, "COMPLETED")


def test_cancel_terminates_the_instance_and_closes_its_tasks(actors, process, user_factory):
    owner = actors[0]
    deploy(actors, process, ONE_TASK)
    instance = begin(owner, process)
    with pytest.raises(PermissionDenied):
        engine.cancel(user_factory(role=Role.VIEWER, unit=process.unit), instance, reason="No")
    engine.cancel(owner, instance, reason="Opened by mistake")
    instance.refresh_from_db()
    assert instance.state == "TERMINATED" and instance.ended_at
    assert token(instance, "UT-0262").state == "CANCELLED"
    assert Task.objects.get(source_object_id=str(token(instance, "UT-0262").pk)).status == "CANCELLED"
    run_jobs()
    assert not instance.incidents.exists()

    stuck = begin(owner, process)
    task = task_at(stuck, "UT-0262")
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    engine.cancel(owner, stuck, reason="Abandoned")
    assert stuck.incidents.get().state == "RESOLVED"
    assert "WORKFLOW_BPMS_INSTANCE_CANCELLED" in audit_actions(instance)
    with pytest.raises(ValidationError):
        engine.cancel(owner, instance, reason="Again")


def test_a_task_cancelled_by_a_person_opens_an_incident_that_retry_reopens(actors, process):
    owner = actors[0]
    deploy(actors, process, ONE_TASK)
    instance = begin(owner, process)
    task = task_at(instance, "UT-0262")
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    incident = instance.incidents.get()
    assert (incident.kind, incident.state, incident.token.wait) == ("TASK_CANCELLED", "OPEN", "INCIDENT")

    engine.retry(owner, incident)
    run_jobs()
    incident.refresh_from_db()
    assert (incident.state, incident.resolved_by) == ("RESOLVED", owner)
    reopened = task_at(instance, "UT-0262")
    assert reopened.pk != task.pk
    complete(owner, instance, "UT-0262")
    assert instance.state == "COMPLETED"
    with pytest.raises(ValidationError):
        engine.retry(owner, incident)


def test_resolve_ends_the_path_and_retry_enters_the_element_again(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0271"),
        element("parallelGateway", "GP-0277"),
        element("exclusiveGateway", "GX-0272"),
        element("endEvent", "EE-0273"),
        element("endEvent", "EE-0278"),
        flow("SF-0274", "SE-0271", "GP-0277"),
        flow("SF-0279", "GP-0277", "EE-0278"),
        flow("SF-0280", "GP-0277", "GX-0272"),
        flow("SF-0275", "GX-0272", "EE-0273", "amount &gt; 1"),
        flow("SF-0276", "GX-0272", "EE-0273", "amount &lt; 0"),
    )
    resolved = begin(owner, process, variables={"amount": 0})
    engine.resolve(owner, resolved.incidents.get(), note="Settled by phone")
    run_jobs()
    resolved.refresh_from_db()
    # The other path ended in the earlier job: its end is the instance's end.
    assert (resolved.state, resolved.end_element) == ("COMPLETED", "EE-0278")
    assert token(resolved, "GX-0272").state == "CANCELLED"
    assert resolved.incidents.get().details["note"] == "Settled by phone"

    retried = begin(owner, process, variables={"amount": "x"})
    incident = retried.incidents.get()
    assert incident.kind == "EXPRESSION"
    m.ProcessInstance.objects.filter(pk=retried.pk).update(variables={"amount": 5})
    engine.retry(owner, incident)
    run_jobs()
    retried.refresh_from_db()
    assert (retried.state, retried.end_element) == ("COMPLETED", "EE-0273")


def test_a_signal_applies_once(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0291"),
        element("parallelGateway", "GP-0292"),
        user_task("UT-0293"),
        user_task("UT-0294"),
        element("endEvent", "EE-0295"),
        flow("SF-0296", "SE-0291", "GP-0292"),
        flow("SF-0297", "GP-0292", "UT-0293"),
        flow("SF-0298", "GP-0292", "UT-0294"),
        flow("SF-0299", "UT-0293", "EE-0295"),
    )
    instance = begin(owner, process)
    complete(owner, instance, "UT-0293")
    tokens = list(instance.tokens.values_list("pk", "state"))
    for job in BackgroundJob.objects.filter(job_type="bpms.signal"):
        handlers["bpms.signal"](job.payload)
    instance.refresh_from_db()
    assert instance.state == "RUNNING"
    assert list(instance.tokens.values_list("pk", "state")) == tokens
    assert not instance.incidents.exists()


def test_only_none_starts_are_started_by_a_person(actors, process, user_factory):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0281"),
        element(
            "startEvent",
            "SE-0282",
            '<bpmn:timerEventDefinition id="TED_1"><bpmn:timeCycle>R2/PT1H</bpmn:timeCycle></bpmn:timerEventDefinition>',
        ),
        element("endEvent", "EE-0283"),
        flow("SF-0284", "SE-0281", "EE-0283"),
        flow("SF-0285", "SE-0282", "EE-0283"),
    )
    with pytest.raises(ValidationError):
        engine.start(owner, process, element_id="SE-0282")
    with pytest.raises(ValidationError):
        engine.start(owner, process, variables={"blob": "x" * 300_000})
    with pytest.raises(ValidationError, match="reserved by the platform: business_key, starter"):
        engine.start(owner, process, variables={"starter": 1, "business_key": "x", "amount": 2})
    with pytest.raises(PermissionDenied):
        engine.start(user_factory(role=Role.VIEWER, unit=process.unit), process)
    assert engine.start(owner, process, element_id="SE-0281").tokens.get().element_id == "SE-0281"
    assert BackgroundJob.objects.filter(unique_key__startswith="bpms-start:").count() == 1
    assert timezone.now() - m.ProcessInstance.objects.get().started_at < timedelta(minutes=1)


def test_input_is_limited_in_size_and_depth_and_refuses_reserved_names_at_its_top_level_only():
    deep = []
    for _level in range(100_000):  # deeper than JSON encodes
        deep = [deep]
    for refused in ({"blob": "x" * 300_000}, {"deep": deep}, ["record"], {"record": 1}):
        with pytest.raises(ValidationError):
            engine.check_input(refused)
    engine.check_input({"amount": 1, "order": {"record": 1, "starter": 2}})


def test_a_disabled_module_fails_the_job_so_it_can_be_run_again(actors, process):
    from core.jobs import load_handlers
    from core.models import ModuleConfiguration

    owner = actors[0]
    deploy(actors, process, ONE_TASK)
    instance = engine.start(owner, process)
    load_handlers()
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    job = BackgroundJob.objects.get(unique_key=f"bpms-start:{instance.pk}")
    with pytest.raises(RuntimeError, match="processes module is disabled"):
        handlers["bpms.signal"](job.payload)
    ModuleConfiguration.objects.filter(pk=1).update(disabled_keys=[])
    run_jobs()
    assert (token(instance, "UT-0262").state, token(instance, "UT-0262").wait) == ("WAITING", "TASK")


def test_pool_members_see_the_task_without_process_rights(actors, process, user_factory):
    from core.models import Capability, RoleAssignment
    from work.models import TaskPoolPolicy
    from work.permissions import can_view_task, task_queryset_for_user

    owner = actors[0]

    def member(code, *capabilities):
        role = AccessRole.objects.create(code=code, name=code.title())
        role.capabilities.add(
            *Capability.objects.filter(
                code__in=["management.tasks.read", "management.tasks.assign", *capabilities]
            )
        )
        user = user_factory(role=None)
        RoleAssignment.objects.create(user=user, role=role, unit=process.unit)
        return role, user

    pool_role, role_member = member("POOL", "management.tasks.execute")  # who carries out its tasks
    _role, capability_member = member("CONTRACTS", "contracts.records.read", "contracts.records.update")
    _role, outsider = member("READER")
    # Pools are claimed by their members (the existing pool behaviour): enable it for both pools.
    for requirement in ({"required_role": pool_role}, {"required_capability_id": "contracts.records.update"}):
        TaskPoolPolicy.objects.create(
            unit=process.unit, self_claim_enabled=True, configured_by=owner, **requirement
        )
    deploy(
        actors,
        process,
        element("startEvent", "SE-0301"),
        element("parallelGateway", "GP-0302"),
        user_task("UT-0303", f"role:{pool_role.id}"),
        user_task("UT-0304", "capability:contracts.records.update"),
        element("endEvent", "EE-0305"),
        flow("SF-0306", "SE-0301", "GP-0302"),
        flow("SF-0307", "GP-0302", "UT-0303"),
        flow("SF-0308", "GP-0302", "UT-0304"),
        flow("SF-0309", "GP-0302", "EE-0305"),
    )
    instance = begin(owner, process)
    by_role, by_capability = task_at(instance, "UT-0303"), task_at(instance, "UT-0304")
    expected = {
        role_member: {by_role},
        capability_member: {by_capability},
        outsider: set(),
        owner: {by_role, by_capability},
    }
    for user, visible in expected.items():
        assert {t for t in (by_role, by_capability) if can_view_task(user, t)} == visible
        listed = task_queryset_for_user(user).filter(source_type="governance.processtoken")
        assert set(listed) == visible
    claimed = work.claim_task(actor=role_member, task=by_role)
    assert claimed.assignee == role_member


def test_an_error_propagates_through_nested_subprocesses(actors, process):
    owner = actors[0]
    inner = (
        element("startEvent", "SE-0324")
        + element("parallelGateway", "GP-0331")
        + user_task("UT-0325")
        + error_end("EE-0326", "ERR-0901")
        + flow("SF-0332", "SE-0324", "GP-0331")
        + flow("SF-0333", "GP-0331", "UT-0325")
        + flow("SF-0334", "GP-0331", "EE-0326")
    )
    outer = chain(("startEvent", "SE-0322"), element("subProcess", "SP-0323", inner), ("endEvent", "EE-0327"))
    deploy(
        actors,
        process,
        chain(("startEvent", "SE-0320"), element("subProcess", "SP-0321", outer), ("endEvent", "EE-0330")),
        element(
            "boundaryEvent", "BE-0328", '<bpmn:errorEventDefinition id="ED_0328" />', attachedToRef="SP-0321"
        ),
        element("endEvent", "EE-0329"),
        flow("SF-0335", "BE-0328", "EE-0329"),
    )
    instance = begin(owner, process)
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0329")
    for ident in ("SP-0321", "SP-0323", "UT-0325"):
        assert token(instance, ident).state == "CANCELLED"
    assert Task.objects.get(source_object_id=str(token(instance, "UT-0325").pk)).status == "CANCELLED"
    assert not instance.incidents.exists()


def test_task_signals_read_the_task_status(actors, process):
    owner = actors[0]
    deploy(actors, process, ONE_TASK)
    instance = begin(owner, process)
    task = task_at(instance, "UT-0262")
    task.status, task.closed_at = "DONE", timezone.now()
    task.save()
    Task.objects.filter(pk=task.pk).update(status="TODO", closed_at=None)  # reopened before the job ran
    run_jobs()
    assert (token(instance, "UT-0262").state, token(instance, "UT-0262").wait) == ("WAITING", "TASK")
    assert not instance.incidents.exists()


@pytest.mark.parametrize(
    ("moment", "text", "due"),
    [
        ((16, 23), "P2D", 20),  # Friday 23:00: two working days
        ((16, 23), "PT30M", 16),  # still today
        ((16, 23), "PT2H", 19),  # past midnight into Saturday: Monday
        ((16, 23), "P1DT2H", 20),  # one working day (Monday), then past midnight: Tuesday
        ((17, 10), "PT1H", 19),  # Saturday: Monday
    ],
)
def test_due_dates_count_working_days(moment, text, due):
    day, hour = moment
    with patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(2026, 10, day, hour))):
        assert engine._due(text, {}).day == due


@pytest.mark.parametrize(
    ("moment", "text", "due"),
    [
        ((2026, 10, 1, 10), "P1M", date(2026, 11, 2)),  # 1 November is a Sunday
        ((2026, 10, 16, 23), "P1M", date(2026, 11, 16)),
        ((2026, 10, 1, 10), "P1M2D", date(2026, 11, 3)),  # the month first, then two working days
        ((2026, 10, 16, 23), "P1MT2H", date(2026, 11, 17)),  # and the hours past midnight
        ((2026, 10, 31, 10), "P4M", date(2027, 3, 1)),  # 28 February 2027 is a Sunday
        ((2026, 1, 31, 10), "P1M", date(2026, 3, 2)),  # 28 February 2026 is a Saturday
        ((2028, 2, 29, 10), "P1Y", date(2029, 2, 28)),
        ((2026, 10, 16, 23), "P1Y", date(2027, 10, 18)),  # 16 October 2027 is a Saturday
        # The digits of a number are no limit on it: int() of more than 4,300 of them would be a ValueError.
        pytest.param((2026, 10, 1, 10), "P" + "0" * 5000 + "1M", date(2026, 11, 2), id="5000 zeros then 1M"),
        pytest.param((2026, 10, 16, 23), "P" + "0" * 5000 + "2D", date(2026, 10, 20), id="5000 zeros, 2D"),
        pytest.param((2026, 10, 16, 23), "PT" + "0" * 5000 + "90.5S", date(2026, 10, 16), id="5000 zeros, S"),
    ],
)
def test_due_dates_add_calendar_months_then_move_to_a_working_day(moment, text, due):
    with patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(*moment))):
        assert engine._due(text, {}) == due


@pytest.mark.parametrize("due_in", ["{wait}", "=wait", "P{days}D", "P{plan.days}D"], ids=str)
def test_the_due_time_is_a_value_too(actors, process, due_in):
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0191"),
            user_task("UT-0192", "owner", govtic__dueIn=due_in),
            ("endEvent", "EE-0193"),
        ),
    )
    variables = {"wait": "P2D", "days": 2, "plan": {"days": 2}}
    task = task_at(begin(actors[0], process, variables=variables), "UT-0192")
    assert task.due_date == WorkCalendar.institutional().add(timezone.localdate(), 2)


@pytest.mark.parametrize(
    ("wait", "message"),
    [
        ("next week", "Enter a duration such as P3D, PT4H or P2W."),
        (5, "Enter a duration such as P3D, PT4H or P2W."),
        (None, "Enter a duration such as P3D, PT4H or P2W."),
        # A number no float holds, and one that is out of range.
        pytest.param("P" + "9" * 5000 + "M", "Durations are limited to 100 years.", id="5000 nines"),
        pytest.param("P" + "9" * 40 + "D", "Durations are limited to 100 years.", id="40 nines"),
        pytest.param("PT0S", "A duration must be at least one minute.", id="zero"),
    ],
)
def test_a_due_time_that_is_no_duration_opens_an_expression_incident(actors, process, wait, message):
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0191"), user_task("UT-0192", govtic__dueIn="{wait}"), ("endEvent", "EE-0193")
        ),
    )
    instance = begin(actors[0], process, variables={"wait": wait})
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id) == ("EXPRESSION", "UT-0192")
    assert incident.message == message
    assert planned_only(instance)


def test_presets_follow_the_value_rule(actors, process):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Intake")
    for key, kind in (
        ("risk", "TEXT"),
        ("note", "TEXT"),
        ("amount", "NUMBER"),
        ("double", "NUMBER"),
        ("gap", "TEXT"),
    ):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title(), field_type=kind)
    presets = (
        '<bpmn:extensionElements><govtic:preset name="risk" value="High" />'
        '<govtic:preset name="note" value="Case {business_key} of {rec.label}" />'
        '<govtic:preset name="amount" value="{total}" /><govtic:preset name="double" value="=total * 2" />'
        '<govtic:preset name="gap" value="{absent}" /></bpmn:extensionElements>'
    )
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0191"),
            user_task("UT-0192", "owner", presets, govtic__template=str(template.pk)),
            ("endEvent", "EE-0193"),
        ),
    )
    instance = begin(owner, process, business_key="K1", variables={"total": 12, "rec": {"label": "L"}})
    # A lone placeholder keeps its kind and a missing one leaves its field empty.
    assert task_at(instance, "UT-0192").custom_values == {
        "risk": "High",
        "note": "Case K1 of L",
        "amount": 12,
        "double": 24,
    }


def test_a_preset_that_fails_opens_an_expression_incident_without_a_task(actors, process):
    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="risk", label="Risk")
    preset = '<bpmn:extensionElements><govtic:preset name="risk" value="=1 / 0" /></bpmn:extensionElements>'
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0191"),
            user_task("UT-0192", "owner", preset, govtic__template=str(template.pk)),
            ("endEvent", "EE-0193"),
        ),
    )
    instance = begin(actors[0], process)
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id) == ("EXPRESSION", "UT-0192")
    assert incident.message == "This expression cannot be evaluated: division by zero"
    assert planned_only(instance)


def test_a_manager_reassigns_a_process_task(actors, process):
    owner, reviewer = actors
    deploy(actors, process, ONE_TASK)
    instance = begin(owner, process)
    task = work.assign_task(
        actor=owner, task=task_at(instance, "UT-0262"), assignee=reviewer, reason="Holiday"
    )
    assert task.assignee == reviewer
    complete(reviewer, instance, "UT-0262")
    assert instance.state == "COMPLETED"


REVIEWED = definitions(
    chain(
        ("startEvent", "SE-0161"),
        ("userTask", "UT-0162", {"govtic__performer": "owner", "name": "Review"}),
        ("endEvent", "EE-0163"),
    )
)


def graph_before_process_row():
    from tests.support.lock_order import GRAPH_LOCK, advisory, requested_in_order, row_lock

    return requested_in_order(
        advisory(GRAPH_LOCK), row_lock("governance_itprocess"), "process row locked before the graph"
    )


@pytest.mark.postgres
def test_an_engine_start_locks_the_graph_before_the_process_row(actors, process):
    adopt(actors, process, REVIEWED)
    with graph_before_process_row():
        engine.start(actors[0], process)
        run_jobs()


@pytest.mark.postgres
def test_owner_adoption_locks_the_graph_before_the_process_row(actors, process):
    owner = actors[0]
    cycle, delivery = implement(actors, process, REVIEWED)
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=owner, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=owner, task=task, target_status="DONE")
    cycle.refresh_from_db()
    with graph_before_process_row():
        bpm.transition(owner, cycle, "adopt", evidence="Procedure accepted", version=cycle.version)


SET_SEEN = element(
    "serviceTask",
    "ST-0172",
    '<bpmn:extensionElements><govtic:param name="seen" value="=true" /></bpmn:extensionElements>',
    govtic__action="set",
)


def test_the_audit_trail_keeps_a_keyed_digest_of_the_variables_and_business_key_not_their_values(
    actors, process
):
    import hashlib
    import json

    from django.utils.crypto import salted_hmac

    deploy(actors, process, chain(("startEvent", "SE-0171"), SET_SEEN, ("endEvent", "EE-0173")))
    instance = begin(
        actors[0], process, variables={"taxpayer": "123.456.789-00"}, business_key="TAXPAYER-4411"
    )
    events = AuditEvent.objects.filter(object_type="governance.processinstance", object_id=str(instance.pk))
    trail = json.dumps([[event.before, event.after, event.metadata] for event in events])
    assert "123.456.789-00" not in trail and "TAXPAYER-4411" not in trail

    def digest(values):  # keyed with the secret key, so a guessed value cannot be confirmed without it
        text = json.dumps(values, sort_keys=True)
        return "hmac-sha256:" + salted_hmac("core.audit.digest", text, algorithm="sha256").hexdigest()

    created = events.get(action="CREATE").after
    assert created["variables"] == digest({"taxpayer": "123.456.789-00"})
    assert created["business_key"] == digest("TAXPAYER-4411")
    plain = hashlib.sha256(json.dumps({"taxpayer": "123.456.789-00"}, sort_keys=True).encode())
    assert plain.hexdigest() not in trail
    merged = next(
        event
        for event in events.filter(action="UPDATE")
        if event.after["variables"] != event.before["variables"]
    )
    assert (merged.before["variables"], merged.after["variables"]) == (
        digest({"taxpayer": "123.456.789-00"}),
        digest({"taxpayer": "123.456.789-00", "seen": True}),
    )


def test_the_audit_trail_keeps_a_keyed_digest_of_a_process_tasks_description_and_fields_not_their_values(
    actors, process, client, user_factory
):
    import json

    from core.audit import digest

    owner = actors[0]
    template = TaskTemplate.objects.create(name="Intake")
    for key in ("taxpayer", "opinion"):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title())
    check = "<bpmn:documentation>Check {taxpayer}</bpmn:documentation>"
    deploy(
        actors,
        process,
        element("startEvent", "SE-0191"),
        element("parallelGateway", "GP-0194"),
        user_task("UT-0192", "owner", check, name="Check", govtic__template=str(template.pk)),
        element(
            "manualTask",
            "MT-0195",
            "<bpmn:documentation>Sign for {taxpayer}</bpmn:documentation>",
            govtic__performer="owner",
            name="Sign",
        ),
        element("endEvent", "EE-0193"),
        flow("SF-0196", "SE-0191", "GP-0194"),
        flow("SF-0197", "GP-0194", "UT-0192"),
        flow("SF-0198", "GP-0194", "MT-0195"),
        flow("SF-0199", "GP-0194", "EE-0193"),
    )
    instance = begin(owner, process, business_key="CASE-9", variables={"taxpayer": "123.456.789-00"})
    checked, signed = task_at(instance, "UT-0192"), task_at(instance, "MT-0195")
    assert checked.custom_values == {"taxpayer": "123.456.789-00"}  # pre-filled
    filled = {"taxpayer": "123.456.789-00", "opinion": "Fraud suspected"}  # its performer fills the other
    work.update_task(actor=owner, task=checked, custom_values=filled)

    def events(task):
        return AuditEvent.objects.filter(object_type="work.task", object_id=str(task.pk))

    # Nowhere in the trail: neither in the tasks' rows nor in any other.
    trail = json.dumps([[e.before, e.after, e.metadata] for e in AuditEvent.objects.all()])
    assert "123.456.789-00" not in trail and "Fraud suspected" not in trail

    # Its title names the task in the history; the description and the fields are the case's. A list of steps
    # plans the task at its start, without values; its token's arrival pre-fills them.
    created = events(checked).get(action="CREATE")
    assert created.after["title"] == "Check · CASE-9"
    assert (created.after["description"], created.after["custom_values"]) == (
        digest("Check 123.456.789-00"),
        digest({}),
    )
    updated = [
        event
        for event in events(checked).filter(action="UPDATE").order_by("occurred_at", "id")
        if event.after["custom_values"] != event.before["custom_values"]
    ][-1]
    assert (updated.before["custom_values"], updated.after["custom_values"]) == (
        digest({"taxpayer": "123.456.789-00"}),
        digest(filled),
    )
    # A manual task keeps a recipe of its description in the snapshot: a digest as well.
    manual = events(signed).get(action="CREATE").after
    assert manual["description"] == digest(signed.description)
    assert manual["source_snapshot"].startswith("hmac-sha256:")

    # Auditors read the digests where they read the values.
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:audit-detail", args=[created.pk]))
    rows = {row["field"]: row["after"] for row in page.context["changes"]}
    assert (page.status_code, rows["Description"], rows["Custom fields"]) == (
        200,
        created.after["description"],
        created.after["custom_values"],
    )
    page = client.get(reverse("management:audit-detail", args=[updated.pk]))
    changed = {
        row["field"]: (row["before"], row["after"]) for row in page.context["changes"] if row["changed"]
    }
    assert changed["Custom fields"] == (updated.before["custom_values"], updated.after["custom_values"])
    assert "Description" not in changed  # its digest stayed

    # Any other task is audited as before.
    ordinary = new_task(owner, title="Ordinary", description="Plain text", custom_values={"taxpayer": "Open"})
    plain = events(ordinary).get(action="CREATE").after
    assert (plain["description"], plain["custom_values"], plain["source_snapshot"]) == (
        "Plain text",
        {"taxpayer": "Open"},
        {},
    )


def test_engine_writes_are_the_systems_not_those_of_who_started_the_job_chain(actors, process):
    from core.audit import audit_actor_id

    owner = actors[0]
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0181"),
            SET_SEEN,
            element("intermediateCatchEvent", "IC-0183", timer("IC-0183", "duration", "PT1H")),
            ("endEvent", "EE-0184"),
        ),
    )
    request = audit_actor_id.set(owner.pk)  # the owner's request starts the instance, the worker runs it
    try:
        instance = engine.start(owner, process)
        run_jobs()
        assert audit_actor_id.get() == owner.pk  # the step restores who was current
    finally:
        audit_actor_id.reset(request)
    events = AuditEvent.objects.filter(object_type="governance.processinstance", object_id=str(instance.pk))
    assert [events.get(action=action).actor for action in ("CREATE", "WORKFLOW_BPMS_INSTANCE_STARTED")] == [
        owner,
        owner,
    ]  # written by the start itself
    moved = events.filter(action="UPDATE")
    assert moved.exists() and not moved.exclude(actor=None).exists()
    # What the engine enqueues carries no actor either; the job it answers keeps who asked.
    assert BackgroundJob.objects.get(unique_key=f"bpms-start:{instance.pk}").actor_id == owner.pk
    assert BackgroundJob.objects.get(unique_key__startswith="bpms-timer:").actor_id is None


def test_an_unexpected_error_in_a_step_is_an_internal_incident_and_the_job_succeeds(
    actors, process, monkeypatch, caplog
):
    adopt(actors, process, REVIEWED)

    def broken(token, node):
        m.ProcessToken.objects.filter(pk=token.pk).update(note="half done")  # rolled back
        raise LookupError("no such row")

    monkeypatch.setitem(engine.ENTER, "userTask", broken)
    instance = begin(actors[0], process)  # run_jobs: the job returns, as it would succeed
    assert instance.state == "RUNNING"
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id, incident.message, incident.details) == (
        "INTERNAL",
        "UT-0162",
        "An unexpected error stopped this step; the error was logged. Retry, or Resolve to end this path.",
        {"error": "LookupError"},  # for the operators, and the log has the rest
    )
    token = instance.tokens.get(element_id="UT-0162")
    assert (token.state, token.wait, token.note) == ("WAITING", "INCIDENT", "")
    assert "no such row" in caplog.text
    monkeypatch.undo()
    engine.retry(actors[0], incident)
    run_jobs()
    assert Task.objects.filter(source_type=engine.SOURCE, title="Review").exists()


def test_retry_after_an_internal_incident_on_a_task_token_closes_its_open_task(actors, process, monkeypatch):
    from core.jobs import load_handlers

    adopt(actors, process, REVIEWED)
    instance = begin(actors[0], process)
    token = instance.tokens.get(element_id="UT-0162")
    first = Task.objects.get(source_type=engine.SOURCE)

    def broken(token):
        raise LookupError("no such row")

    monkeypatch.setattr(engine, "_task_closed", broken)
    load_handlers()
    handlers["bpms.signal"]({"kind": "task", "token": str(token.pk), "status": "TODO"})
    incident = instance.incidents.get(kind="INTERNAL")
    monkeypatch.undo()
    engine.retry(actors[0], incident)
    run_jobs()
    first.refresh_from_db()
    assert first.status == "CANCELLED"
    assert Task.objects.filter(source_type=engine.SOURCE).exclude(status="CANCELLED").count() == 1


def test_a_task_names_its_case_in_its_title_and_notice_and_fills_its_documentation(actors, process):
    owner = actors[0]
    doc = "<bpmn:documentation>Pay {amount} for {business_key}{missing}, {not a name}</bpmn:documentation>"
    long_name = "Check" * 47  # 235 characters: the reference is cut at the title's 240
    deploy(
        actors,
        process,
        element("startEvent", "SE-0341"),
        element("parallelGateway", "GP-0342"),
        user_task("UT-0343", "owner", doc, name="Review"),
        user_task(
            "UT-0344", "owner", f"<bpmn:documentation>{'x' * 10_001}</bpmn:documentation>", name=long_name
        ),
        user_task("UT-0338", "owner", f"<bpmn:documentation>{'x' * 9_999} {{amount}}</bpmn:documentation>"),
        element("endEvent", "EE-0348"),
        flow("SF-0345", "SE-0341", "GP-0342"),
        flow("SF-0346", "GP-0342", "UT-0343"),
        flow("SF-0347", "GP-0342", "UT-0344"),
        flow("SF-0339", "GP-0342", "UT-0338"),
        flow("SF-0349", "GP-0342", "EE-0348"),
    )
    instance = begin(owner, process, business_key="CASE-7", variables={"amount": 1200})
    task = task_at(instance, "UT-0343")
    # The step, then the instance's title: its reference here (a record's label below); any other brace stays.
    assert (task.title, task.description) == ("Review · CASE-7", "Pay 1200 for CASE-7, {not a name}")
    notice = Notification.objects.get(dedup_key=f"bpms-task:{token(instance, 'UT-0343').pk}:{owner.pk}")
    assert (notice.title, notice.message) == ("Process task: Review · CASE-7", "Case handling · CASE-7")
    long = task_at(instance, "UT-0344")
    # A documentation stays as written when its filled text would pass the 10,000 characters a text may have:
    # without placeholders, or with case data that passes them (the case goes on).
    assert (long.title, len(long.description)) == (f"{long_name} · CASE-7"[:240], 10_001)
    assert task_at(instance, "UT-0338").description == f"{'x' * 9_999} {{amount}}"
    assert not instance.incidents.exists()
    pilot = begin(owner, process, business_key="CASE-8", is_test=True)
    assert task_at(pilot, "UT-0343").title == "Test · Review · CASE-8"


def test_a_task_template_starts_with_the_variables_of_its_keys_that_its_fields_accept(actors, process):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Intake")
    for key, kind, options, active in (
        ("amount", "NUMBER", "", True),
        ("due", "DATE", "", True),
        ("level", "CHOICE", "low\nhigh", True),
        ("risk", "TEXT", "", True),
        ("old", "TEXT", "", False),
    ):
        TaskFieldDefinition.objects.create(
            template=template, key=key, label=key.title(), field_type=kind, options=options, active=active
        )
    preset = '<bpmn:extensionElements><govtic:preset name="risk" value="High" /></bpmn:extensionElements>'
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0351"),
            user_task("UT-0352", "owner", preset, govtic__template=str(template.pk)),
            ("endEvent", "EE-0353"),
        ),
    )
    variables = {"amount": "1200.50", "due": "next week", "level": "high", "risk": "Low", "old": "Kept"}
    instance = begin(owner, process, variables=variables | {"salary": 9000})
    # Each active field takes the variable of its key, typed, when it accepts it (``due`` is no date); its
    # initial value wins, and no other variable reaches the task.
    assert task_at(instance, "UT-0352").custom_values == {"amount": 1200.5, "level": "high", "risk": "High"}


def test_a_text_field_starts_with_a_number_or_yes_no_as_a_text_reads_it_and_labels_only_with_texts(
    actors, process
):
    template = TaskTemplate.objects.create(name="Intake")
    fields = {"flag": "TEXT", "ratio": "TEXT", "order": "TEXT", "items": "TEXT"}
    for key, kind in (fields | {"tags": "LABELS", "codes": "LABELS", "note": "LABELS"}).items():
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title(), field_type=kind)
    task = user_task("UT-0372", "owner", govtic__template=str(template.pk))
    deploy(actors, process, chain(("startEvent", "SE-0371"), task, ("endEvent", "EE-0373")))
    variables = {"flag": True, "ratio": 12.0, "order": {"id": 1}, "items": ["a"]}
    variables |= {"tags": ["b", "a"], "codes": ["a", 1], "note": "a, b"}
    instance = begin(actors[0], process, variables=variables)
    # A record fits no field, and a list only a labels field, which takes nothing but a list of texts.
    assert task_at(instance, "UT-0372").custom_values == {"flag": "true", "ratio": "12", "tags": ["a", "b"]}


def test_a_request_names_its_tasks_and_fills_them_with_its_answers(actors, process):
    """A process started by a task of a template (a request) titles its tasks with the request's label, and
    their fields start with its answers of their keys, unless the process set a variable of that key."""
    owner = actors[0]
    request, review = TaskTemplate.objects.create(name="Purchase"), TaskTemplate.objects.create(name="Review")
    for template in (request, review):
        for key, kind in (("amount", "NUMBER"), ("note", "TEXT")):
            TaskFieldDefinition.objects.create(template=template, key=key, label=key.title(), field_type=kind)
    then = (
        element(
            "serviceTask",
            "ST-0802",
            '<bpmn:extensionElements><govtic:param name="note" value="Checked" /></bpmn:extensionElements>',
            govtic__action="set",
        ),
        user_task("UT-0803", "owner", name="Review", govtic__template=str(review.pk)),
    )
    adopt(actors, process, record_event("work.task", "created", template=request, then=then))
    # Added since approval, which refuses it: the record's data never reaches the task through it.
    TaskFieldDefinition.objects.create(template=review, key="record", label="Record", field_type="LABELS")
    new_task(owner, title="Laptops", template=request, custom_values={"amount": 900, "note": "Urgent"})
    run_jobs()
    task = task_at(process.instances.get(), "UT-0803")
    assert task.title == "Review · Laptops"  # the record's label, not the reference (its id)
    assert task.custom_values == {"amount": 900, "note": "Checked"}


def test_an_open_pool_notifies_who_may_take_its_task_at_most_fifty_and_a_closed_one_nobody(
    actors, process, user_factory, other_unit
):
    from work.models import TaskPoolPolicy

    owner = actors[0]
    capabilities = {
        code: Capability.objects.filter(code__in=names)
        for code, names in (
            ("OPEN", ["management.tasks.read", "management.tasks.execute"]),  # a role that carries out tasks
            ("CLOSED", ["management.tasks.read", "management.tasks.execute"]),
            ("CLAIM", ["management.tasks.read", "management.tasks.assign"]),  # takes tasks on from pools
        )
    }
    roles = {code: AccessRole.objects.create(code=code, name=code.title()) for code in capabilities}
    for code, role in roles.items():
        role.capabilities.add(*capabilities[code])
    # The tasks go to a team below the process unit: its pools, not the process unit's, are told.
    team = OrganizationUnit.objects.create(code="TEAM", name="Team", parent=process.unit)
    for code in ("OPEN", "CLOSED"):  # adoption needs both pools open
        TaskPoolPolicy.objects.create(
            unit=team, required_role=roles[code], self_claim_enabled=True, configured_by=owner
        )

    def person(*codes, unit=team):
        user = user_factory(role=None)
        for code in codes:
            RoleAssignment.objects.create(user=user, role=roles[code], unit=unit)
        return user

    # Created first, so that the cap of 50 in a stable order cannot hide that they are left out.
    person("OPEN")  # a member who cannot take tasks on
    person("OPEN", "CLAIM", unit=process.unit)  # who may take them on in the process unit, not in the team
    person("OPEN", "CLAIM", unit=other_unit)  # a member of another unit
    person("CLOSED", "CLAIM")
    members = [person("OPEN", "CLAIM") for _n in range(51)]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0361"),
        element("parallelGateway", "GP-0362"),
        user_task("UT-0363", f"role:{roles['OPEN'].id}", name="Triage", govtic__unit=str(team.pk)),
        user_task("UT-0364", f"role:{roles['CLOSED'].id}", govtic__unit=str(team.pk)),
        element("endEvent", "EE-0368"),
        flow("SF-0365", "SE-0361", "GP-0362"),
        flow("SF-0366", "GP-0362", "UT-0363"),
        flow("SF-0367", "GP-0362", "UT-0364"),
        flow("SF-0369", "GP-0362", "EE-0368"),
    )
    TaskPoolPolicy.objects.filter(required_role=roles["CLOSED"]).update(self_claim_enabled=False)
    instance = begin(owner, process, business_key="CASE-9")
    task = task_at(instance, "UT-0363")
    notices = Notification.objects.filter(dedup_key__startswith=f"bpms-task:{token(instance, 'UT-0363').pk}:")
    assert {notice.recipient for notice in notices} == set(members[:50])  # in a stable order: the first 50
    assert {(n.title, n.message, n.link) for n in notices} == {
        (
            "Process task: Triage · CASE-9",
            "Case handling · CASE-9",
            reverse("management:task-detail", args=[task.pk]),
        )
    }
    assert not Notification.objects.filter(dedup_key__startswith=f"bpms-task:{token(instance, 'UT-0364').pk}")


def test_the_notices_of_a_pool_task_settle_for_the_others_when_one_takes_it_on_and_all_when_it_closes(
    actors, process
):
    from work.models import TaskPoolPolicy

    owner, member = actors
    role = AccessRole.objects.get(pk="BPM_TEST")
    TaskPoolPolicy.objects.create(
        unit=process.unit, required_role=role, self_claim_enabled=True, configured_by=owner
    )
    pool_task = user_task("UT-0392", f"role:{role.id}")
    deploy(actors, process, chain(("startEvent", "SE-0391"), pool_task, ("endEvent", "EE-0393")))
    instance = begin(owner, process)
    task, about = task_at(instance, "UT-0392"), f"governance.processtoken:{token(instance, 'UT-0392').pk}"

    def asked():
        """Who still has an open request to act on the task."""
        return set(Notification.objects.filter(about=about, read_at=None).values_list("recipient", flat=True))

    assert asked() == {owner.pk, member.pk}
    work.claim_task(actor=member, task=task)
    assert asked() == {member.pk}  # it is no longer the others' to take on
    complete(member, instance, "UT-0392")
    assert (instance.state, asked()) == ("COMPLETED", set())


def test_a_step_sends_its_task_pool_and_incident_notices_only_once_its_job_commits(
    actors, process, django_capture_on_commit_callbacks
):
    """The job holds the graph lock until it commits: the notices wait for its commit, outside the lock."""
    from core.jobs import load_handlers
    from work.models import TaskPoolPolicy

    owner, member = actors
    role = AccessRole.objects.get(pk="BPM_TEST")
    TaskPoolPolicy.objects.create(
        unit=process.unit, required_role=role, self_claim_enabled=True, configured_by=owner
    )
    deploy(
        actors,
        process,
        element("startEvent", "SE-0394"),
        element("parallelGateway", "GP-0395"),
        user_task("UT-0396"),  # the owner's
        user_task("UT-0397", f"role:{role.id}"),  # an open pool's
        element("exclusiveGateway", "GX-0398"),  # no path holds: an incident
        element("endEvent", "EE-0399"),
        element("endEvent", "EE-0400"),
        flow("SF-0401", "SE-0394", "GP-0395"),
        flow("SF-0402", "GP-0395", "UT-0396"),
        flow("SF-0403", "GP-0395", "UT-0397"),
        flow("SF-0404", "GP-0395", "GX-0398"),
        flow("SF-0405", "GX-0398", "EE-0399", "amount &gt; 10"),
        flow("SF-0406", "GX-0398", "EE-0400", "amount &lt; 0"),
    )
    instance = engine.start(owner, process, variables={"amount": 6})
    load_handlers()
    with django_capture_on_commit_callbacks() as after_commit:  # the job, not yet committed
        handlers["bpms.signal"](BackgroundJob.objects.get(job_type="bpms.signal").payload)
    told = Notification.objects.filter(dedup_key__startswith="bpms-")
    assert task_at(instance, "UT-0396") and task_at(instance, "UT-0397") and instance.incidents.exists()
    assert not told.exists()
    for callback in after_commit:
        callback()
    tasks = {ident: token(instance, ident).pk for ident in ("UT-0396", "UT-0397")}
    incident = instance.incidents.get()
    assert set(told.values_list("dedup_key", flat=True)) == {
        f"bpms-task:{tasks['UT-0396']}:{owner.pk}",
        *(f"bpms-task:{tasks['UT-0397']}:{user.pk}" for user in (owner, member)),
        *(f"bpms-incident:{incident.pk}:{user.pk}" for user in engine._operators(instance)),
    }


def run_a_job_that_cancels_the_pool_task_it_creates(actors, process):
    """A pool task, and in the job that creates it another path whose uncaught error ends the instance."""
    from work.models import TaskPoolPolicy

    owner = actors[0]
    role = AccessRole.objects.get(pk="BPM_TEST")
    TaskPoolPolicy.objects.create(
        unit=process.unit, required_role=role, self_claim_enabled=True, configured_by=owner
    )
    deploy(
        actors,
        process,
        element("startEvent", "SE-0407"),
        element("parallelGateway", "GP-0408"),
        user_task("UT-0409", f"role:{role.id}"),
        element("task", "T-0410"),  # a step more: the task exists when the error ends the instance
        error_end("EE-0411", "ERR-0902"),
        flow("SF-0412", "SE-0407", "GP-0408"),
        flow("SF-0413", "GP-0408", "UT-0409"),
        flow("SF-0414", "GP-0408", "T-0410"),
        flow("SF-0415", "T-0410", "EE-0411"),
    )
    return begin(owner, process)


def test_the_notices_of_a_task_its_own_job_cancels_are_sent_and_settled(actors, process):
    """Another path fails the instance in the job that created the task: its pool is told and the notices
    settle, as for any task cancelled once it was told."""
    owner, member = actors
    instance = run_a_job_that_cancels_the_pool_task_it_creates(actors, process)
    held = token(instance, "UT-0409")
    task = Task.objects.get(source_key=f"governance.processtoken:{held.pk}:UT-0409")
    notices = Notification.objects.filter(about=f"governance.processtoken:{held.pk}")
    assert (instance.state, held.state, task.status) == ("FAILED", "CANCELLED", "CANCELLED")
    assert {notice.recipient for notice in notices} == {owner, member}
    assert all(notice.read_at for notice in notices)


@pytest.mark.parametrize("failing", ["notify", "settle_requests"])
def test_a_notice_or_a_settle_that_fails_after_the_commit_is_logged_and_fails_nothing_else(
    actors, process, monkeypatch, caplog, failing
):
    """A callback of a committed job that fails is logged by its name: a callable without one (a partial) made
    the log itself raise, after the commit, which failed the job and dropped the callbacks after it."""

    def refuse(*args, **kwargs):
        raise RuntimeError("refused after the commit")

    monkeypatch.setattr(engine, failing, refuse)
    instance = run_a_job_that_cancels_the_pool_task_it_creates(actors, process)  # run_jobs() does not raise
    assert (instance.state, token(instance, "UT-0409").state) == ("FAILED", "CANCELLED")
    assert "in on_commit() (refused after the commit)" in caplog.text


def test_an_incident_notifies_the_owner_and_the_process_operators_of_its_unit_at_most_fifty_in_all(
    actors, process, user_factory, other_unit
):
    owner, manager = actors  # both execute processes in the process unit
    roles = {
        code: AccessRole.objects.create(code=code, name=code.title())
        for code in ("OPERATE", "READ")  # operates the processes of a unit, or only reads them
    }
    roles["OPERATE"].capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    roles["READ"].capabilities.add(*Capability.objects.filter(code="portfolio.processes.read"))

    def person(code, unit=process.unit):
        user = user_factory(role=None)
        RoleAssignment.objects.create(user=user, role=roles[code], unit=unit)
        return user

    # Created first, so that the cap of 50 in a stable order cannot hide that they are left out.
    person("READ")
    person("OPERATE", unit=other_unit)
    operators = [person("OPERATE") for _n in range(50)]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0371"),
        element("exclusiveGateway", "GX-0372"),
        element("endEvent", "EE-0373"),
        element("endEvent", "EE-0374"),
        flow("SF-0375", "SE-0371", "GX-0372"),
        flow("SF-0376", "GX-0372", "EE-0373", "amount &gt; 10"),
        flow("SF-0377", "GX-0372", "EE-0374", "amount &lt; 0"),
    )

    def told(instance):
        incident = instance.incidents.get()
        notices = Notification.objects.filter(dedup_key__startswith=f"bpms-incident:{incident.pk}:")
        assert all(
            notice.dedup_key == f"bpms-incident:{incident.pk}:{notice.recipient_id}" for notice in notices
        )
        return [notice.recipient for notice in notices]

    recipients = told(begin(manager, process, variables={"amount": 6}))
    # The owner, who operates the unit's processes too, once; then the others in a stable order: 50 in all.
    assert len(recipients) == 50 and set(recipients) == {owner, manager, *operators[:48]}
    # A test run's tells its owner and whoever started it (once if it is the owner), not the other operators.
    started = told(begin(manager, process, variables={"amount": 6}, is_test=True))
    assert len(started) == 2 and set(started) == {owner, manager}
    assert told(begin(owner, process, variables={"amount": 6}, is_test=True)) == [owner]


def test_vacant_position_process_handles_condition_error_test_incident_and_fixed_people(
    actors, process, unit, user_factory, django_capture_on_commit_callbacks
):
    from django.contrib.auth import get_user_model

    from core.holders import holder_for
    from core.models import JobPosition, JobPositionKind, Position, ServiceAccount
    from work.models import Project

    owner, starter = actors
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="VAC-ENG", name="Analyst")
    vacant_pos = Position.objects.create(unit=unit, career_position=career)
    vacant_holder = holder_for(position=vacant_pos)
    vacant_proc = m.ITProcess.objects.create(
        code="PROC-VAC",
        name="Vacant process",
        description="Vacant position owned",
        purpose="Test",
        inputs="In",
        outputs="Out",
        unit=unit,
        owner=None,
        owner_holder=vacant_holder,
        category=process.category,
        next_review=process.next_review,
    )
    deploy(actors, process, chain(("startEvent", "SE-0951"), ("endEvent", "EE-0952")))
    deployment = process.deployments.first()

    # Bug 1: _condition with ExpressionError on vacant owner must not crash on_commit with [None].
    with django_capture_on_commit_callbacks(execute=True):
        message = engine._condition(vacant_proc, "SE-0951", "1 / 0 == 1", {})
    assert "cannot be evaluated" in message
    assert not Notification.objects.filter(dedup_key__startswith=f"bpms-condition:{vacant_proc.pk}:").exists()

    # Bug 2: _operators on a test run with vacant owner and None/ServiceAccount starter must not raise ExpressionError.
    svc_user = get_user_model().objects.create_user(username="svc-bpms-vacant", is_active=True)
    ServiceAccount.objects.create(user=svc_user, owner=owner)
    inst_none = m.ProcessInstance.objects.create(
        deployment=deployment, process=vacant_proc, unit=unit, is_test=True, started_by=None
    )
    inst_svc = m.ProcessInstance.objects.create(
        deployment=deployment, process=vacant_proc, unit=unit, is_test=True, started_by=svc_user
    )
    inst_human = m.ProcessInstance.objects.create(
        deployment=deployment, process=vacant_proc, unit=unit, is_test=True, started_by=starter
    )
    assert engine._operators(inst_none) == []
    assert engine._operators(inst_svc) == []
    assert engine._operators(inst_human) == [starter]

    # Bug 3: _fixed_people & _team_problem with actor=None and vacant process.owner must return a clear problem string.
    proj = Project.objects.create(
        code="PRJ-VAC",
        title="Vacant test project",
        unit=unit,
        manager=owner,
        created_by=owner,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=30),
    )
    starter_graph = {
        "nodes": {"UT-1": {"name": "Start step", "task": {"performer": "starter", "unit": None}}}
    }
    owner_graph = {"nodes": {"UT-2": {"name": "Owner step", "task": {"performer": "owner", "unit": None}}}}
    assert engine._fixed_people(starter_graph, vacant_proc, actor=None) == {None: ["Start step"]}
    assert engine._team_problem(starter_graph, vacant_proc, proj, actor=None) == (
        "No one occupies this position or the seats above it."
    )
    assert engine._team_problem(owner_graph, vacant_proc, proj, actor=None) == (
        "No one occupies this position or the seats above it."
    )


def test_responsibility_holder_rejects_non_task_roles_and_checks_call_activity_lane_unit(
    actors, process, unit, user_factory
):
    owner, _reviewer = actors
    parent_unit = OrganizationUnit.objects.create(code="PAR-UNIT", name="Parent Unit")
    unit.parent = parent_unit
    unit.save()

    template = TaskTemplate.objects.create(name="Bound template")
    xml = definitions(
        '<bpmn:extensionElements><govtic:responsibility key="approver" name="Approver" /></bpmn:extensionElements>'
        f'<bpmn:laneSet id="LS-1"><bpmn:lane id="LN-1" govtic:performer="binding:approver" govtic:unit="{parent_unit.pk}">'
        "<bpmn:flowNodeRef>CA-1</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
        + chain(
            ("startEvent", "SE-1"),
            element("callActivity", "CA-1", calledElement=f"task-template:{template.pk}"),
            ("endEvent", "EE-1"),
        ),
        root=ERRORS,
    )
    adopt(actors, process, xml)

    # Bug 4: Non-task roles (ADMIN, VIEWER) must be rejected by _check_holder / engine.start.
    for code in (Role.ADMIN, Role.VIEWER):
        bad_role = AccessRole.objects.get(code=code)
        with pytest.raises(ValidationError, match="cannot carry out tasks"):
            engine.start(owner, process, responsibilities={"approver": f"role:{bad_role.id}"})

    # Bug 5: _bound_units includes callActivity with task_template reading its lane unit, so a user who can
    # execute tasks in process.unit but NOT in parent_unit must be rejected.
    from core.access_control import granular_codes_for_capability
    from core.models import CapabilityCode

    exec_role = AccessRole.objects.create(code="EXEC_CALL", name="Task executor")
    exec_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.TASKS_MANAGE))
    )
    local_only = user_factory(role=None)
    RoleAssignment.objects.create(user=local_only, role=exec_role, unit=unit)
    with pytest.raises(ValidationError, match=parent_unit.name):
        engine.start(owner, process, responsibilities={"approver": f"user:{local_only.pk}"})

    parent_executor = user_factory(role=None)
    RoleAssignment.objects.create(user=parent_executor, role=exec_role, unit=parent_unit)
    inst = begin(owner, process, responsibilities={"approver": f"user:{parent_executor.pk}"})
    assert inst.state == "RUNNING"


def test_call_activity_task_template_checks_team_and_vacant_performers_before_start(
    actors, process, unit, user_factory
):
    from core.holders import holder_for
    from core.models import JobPosition, JobPositionKind, Position
    from work.models import Project, ProjectMember, TaskStatus, TaskStructure

    owner, _reviewer = actors
    template = TaskTemplate.objects.create(name="Call template")

    # 1. Vacant owner + starter lane performer on callActivity + task_template.
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="CA-VAC", name="Analyst")
    vacant_pos = Position.objects.create(unit=unit, career_position=career)
    vacant_proc = m.ITProcess.objects.create(
        code="PROC-CA-VAC",
        name="Vacant CA process",
        description="Vacant CA",
        purpose="Test",
        inputs="In",
        outputs="Out",
        unit=unit,
        owner=owner,
        lifecycle=m.Lifecycle.ACTIVE,
        category=process.category,
        next_review=process.next_review,
    )
    proj = Project.objects.create(
        code="PRJ-CA-TEAM",
        title="CA team project",
        unit=unit,
        manager=owner,
        created_by=owner,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=30),
    )
    delivery = Task.objects.create(
        project=proj,
        title="Delivery",
        assignee=owner,
        structure_type=TaskStructure.PACKAGE,
        status=TaskStatus.TODO,
        created_by=owner,
    )
    ca_starter_graph = {
        "lanes": {"LN-1": {"performer": "starter", "unit": None}},
        "nodes": {
            "CA-1": {
                "kind": "callActivity",
                "name": "Call step",
                "lane": "LN-1",
                "task": None,
                "call": {"task_template": str(template.pk)},
            }
        },
    }

    # 2. start_in_project rejects off-team fixed user on callActivity + task_template before starting.
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    xml_outsider = definitions(
        f'<bpmn:laneSet id="LS-1"><bpmn:lane id="LN-1" govtic:performer="user:{outsider.pk}" govtic:unit="{unit.pk}">'
        "<bpmn:flowNodeRef>CA-1</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
        + chain(
            ("startEvent", "SE-1"),
            element("callActivity", "CA-1", calledElement=f"task-template:{template.pk}"),
            ("endEvent", "EE-1"),
        ),
        root=ERRORS,
    )
    dep = adopt(actors, process, xml_outsider)
    m.ProcessDeployment.objects.filter(pk=dep.pk).update(project_use=True)
    with pytest.raises(ValidationError, match="before starting this process"):
        engine.start_in_project(owner, process, proj, business_key="CA-OUT", parent=delivery)
    assert not process.instances.exists()

    from tests.support.bpm import another

    # 3. start_in_project rejects unrepresented lane unit on callActivity + task_template.
    child_unit = OrganizationUnit.objects.create(code="CA-CHILD", name="Child CA Unit", parent=unit)
    member = user_factory(role=Role.GOVERNANCE_MANAGER, unit=child_unit)
    proc_unit = another(process, "CA-UNIT")
    xml_unit = definitions(
        f'<bpmn:laneSet id="LS-2"><bpmn:lane id="LN-2" govtic:performer="owner" govtic:unit="{child_unit.pk}">'
        "<bpmn:flowNodeRef>CA-2</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
        + chain(
            ("startEvent", "SE-2"),
            element("callActivity", "CA-2", calledElement=f"task-template:{template.pk}"),
            ("endEvent", "EE-2"),
        ),
        root=ERRORS,
    )
    dep_unit = adopt(actors, proc_unit, xml_unit)
    m.ProcessDeployment.objects.filter(pk=dep_unit.pk).update(project_use=True)
    with pytest.raises(ValidationError, match=child_unit.name):
        engine.start_in_project(owner, proc_unit, proj, business_key="CA-UNIT", parent=delivery)
    assert not proc_unit.instances.exists()

    # Adding a member of child_unit allows start_in_project to succeed.
    ProjectMember.objects.create(project=proj, user=member, unit=child_unit, added_by=owner)
    inst = engine.start_in_project(owner, proc_unit, proj, business_key="CA-OK", parent=delivery)
    assert inst.state == "RUNNING"

    # 4. _fixed_people, _team_problem, and _event_project reject callActivity + task_template with vacant starter.
    xml_vacant_event = definitions(
        '<bpmn:laneSet id="LS-3"><bpmn:lane id="LN-3" govtic:performer="starter">'
        "<bpmn:flowNodeRef>CA-3</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
        + chain(
            element(
                "startEvent",
                "SE-0801",
                '<bpmn:conditionalEventDefinition id="CED_0801" />',
                govtic__objectType="work.task",
                govtic__trigger="delivered",
            ),
            element("callActivity", "CA-3", calledElement=f"task-template:{template.pk}"),
            ("endEvent", "EE-0809"),
        ),
        root=ERRORS,
    )
    vacant_dep = adopt(actors, vacant_proc, xml_vacant_event)
    m.ProcessDeployment.objects.filter(pk=vacant_dep.pk).update(project_use=True)
    m.ITProcess.objects.filter(pk=vacant_proc.pk).update(
        owner=None, owner_holder=holder_for(position=vacant_pos)
    )
    vacant_proc.refresh_from_db()

    assert engine._fixed_people(ca_starter_graph, vacant_proc, actor=None) == {None: ["Call step"]}
    assert engine._team_problem(ca_starter_graph, vacant_proc, proj, actor=None) == (
        "No one occupies this position or the seats above it."
    )
    trigger = m.ProcessStartTrigger(object_type="work.task", message_name="delivered")
    _p, _d, refusal = engine._event_project(trigger, vacant_proc, delivery, actor=None)
    assert refusal == "No one occupies this position or the seats above it."
