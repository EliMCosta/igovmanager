import hashlib
import hmac
import itertools
import json
from unittest.mock import Mock, patch
from xml.sax.saxutils import quoteattr

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.jobs import handlers, load_handlers
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    JobStatus,
    Notification,
    OrganizationUnit,
    RoleAssignment,
)
from governance import models as m
from governance.bpm_views import execution_choices
from governance.bpms_models import ProcessConnector, ProcessInstance, ProcessToken
from governance.services import bpms_engine as engine
from governance.services.bpms_events import CATALOG, OFFSETS
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, run_jobs
from work import services as work
from work.models import Task
from work.project_services import WorkCalendar

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

ORIGIN = "https://api.example"
ERRORS = (
    '<bpmn:error id="ERR-0901" errorCode="SERVICE" /><bpmn:error id="ERR-0902" errorCode="HTTP_500" />'
    '<bpmn:message id="MSG-0903" name="Case opened" />'
)
RESOLVED = [(0, 0, 0, "", ("8.8.8.8", 443))]


@pytest.fixture
def connector(settings, unit, actors):
    settings.BPMS_ALLOWED_ORIGINS = {ORIGIN}
    settings.BPMS_ALLOWED_PRIVATE_ORIGINS = set()
    return ProcessConnector.objects.create(
        code="crm", name="CRM", unit=unit, base_url=f"{ORIGIN}/v1", secret="s" * 32, created_by=actors[0]
    )


def params(**values):
    entries = "".join(f"<govtic:param name={quoteattr(n)} value={quoteattr(v)} />" for n, v in values.items())
    return f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>"


def service(ident, action, inner="", **attributes):
    return element("serviceTask", ident, inner, govtic__action=action, **attributes)


def deploy(actors, process, *middle, boundary=None, task_start=False):
    """Start SE-0701 → ``middle`` → EE-0799; ``boundary`` (error ref) on the first middle element
    leads to EE-0798; ``task_start`` adds a start SE-0700 on a task event before the first one, which an
    update record needs (no task of these tests becomes blocked, so ``begin`` makes the subject)."""
    body = chain(element("startEvent", "SE-0701"), *middle, element("endEvent", "EE-0799"))
    first = middle[0].split('id="', 1)[1].split('"', 1)[0] if middle else None
    if task_start:
        body += element(
            "startEvent",
            "SE-0700",
            '<bpmn:conditionalEventDefinition id="CED_0700" />',
            govtic__objectType="work.task",
            govtic__trigger="state:status:BLOCKED",
        ) + flow("SF-0700", "SE-0700", first)
    if boundary:
        host = first
        reference = f' errorRef="{boundary}"' if boundary != "any" else ""
        body += element(
            "boundaryEvent",
            "BE-0797",
            f'<bpmn:errorEventDefinition id="ED_0797"{reference} />',
            attachedToRef=host,
        )
        body += element("endEvent", "EE-0798") + flow("SF-0796", "BE-0797", "EE-0798")
    return adopt(actors, process, definitions(body, root=ERRORS))


def begin(actor, process, *, about=None, **options):
    """``process`` started and run; ``about``, a record the instance is made about before its first step runs,
    as a record-event start would make it (the engine takes a record only at one)."""
    instance = engine.start(actor, process, **options)
    if about is not None:
        ProcessInstance.objects.filter(pk=instance.pk).update(
            subject_type=about._meta.label_lower, subject_id=str(about.pk)
        )
    run_jobs()
    instance.refresh_from_db()
    return instance


def streamed(response):
    """A transport's answer is a stream not yet read (a built Response with bytes is already read)."""
    if not isinstance(response, httpx.Response) or not response.is_stream_consumed:
        return response
    return httpx.Response(response.status_code, headers=response.headers, content=iter([response.content]))


def network(*responses):
    """The resolver and the transport mocked: each call answers the next response (or raises it)."""
    return (
        patch("core.outbound.socket.getaddrinfo", return_value=RESOLVED),
        patch(
            "httpx.HTTPTransport.handle_request", autospec=True, side_effect=[streamed(r) for r in responses]
        ),
    )


def run_with(*responses):
    resolver, transport = network(*responses)
    with resolver, transport as sent:
        run_jobs()
    return sent


def incident(instance):
    return instance.incidents.get(state="OPEN")


# Internal actions ----------------------------------------------------------------------------


def test_set_assigns_variables_and_goes_on(actors, process):
    deploy(
        actors, process, service("ST-0702", "set", params(total="=amount * 2", label="Case {business_key}"))
    )
    instance = begin(actors[0], process, variables={"amount": 4}, business_key="K1")
    assert instance.state == "COMPLETED"
    assert instance.variables == {"amount": 4, "total": 8, "label": "Case K1"}


CASE = {
    "amount": 4,
    "ratio": 2.5,
    "who": "ANA",
    "paid": True,
    "tags": ["a"],
    "rec": {"label": "L", "n": 7},
}


def test_a_parameter_is_text_unless_it_holds_placeholders_or_an_expression(actors, process):
    """Literal by default; ``{name}`` inserts a case value (a lone one keeps its kind); ``=`` computes."""
    texts = {
        "plain": "Approved",
        "word": "done",
        "iso": "P3D",
        "digits": "5",
        "variable": "amount",  # the word, not a lookup of the variable
        "sentence": "Case {business_key} of {rec.label}",
        "number": "{amount}",
        "decimal": "{ratio}",
        "flag": "{paid}",
        "list": "{tags}",
        "copy": "{rec}",
        "nested": "{rec.n}",
        "missing": "{absent}",
        "blank": "Hello {absent}!",
        "rendered": "{paid} {tags} {rec} {ratio} {absent}.",
        "computed": "=amount * 2",
        "lowered": "=lower(who)",
        "stray": "stray { brace",
        "quoted": "'done'",
    }
    deploy(actors, process, service("ST-0702", "set", params(**texts)))
    instance = begin(actors[0], process, business_key="K1", variables=CASE)
    assert instance.state == "COMPLETED"
    assert instance.variables == CASE | {
        "plain": "Approved",
        "word": "done",
        "iso": "P3D",
        "digits": "5",
        "variable": "amount",
        "sentence": "Case K1 of L",
        "number": 4,
        "decimal": 2.5,
        "flag": True,
        "list": ["a"],
        "copy": {"label": "L", "n": 7},
        "nested": 7,
        "missing": None,
        "blank": "Hello !",
        "rendered": 'true ["a"] {"label":"L","n":7} 2.5 .',
        "computed": 8,
        "lowered": "ana",
        "stray": "stray { brace",
        "quoted": "'done'",  # the quotes are part of a plain text
    }
    assert type(instance.variables["number"]) is int and instance.variables["flag"] is True


def test_texts_of_notices_and_tasks_fill_in_case_values(actors, process):
    owner, starter = actors
    deploy(
        actors,
        process,
        service(
            "ST-0702",
            "notify",
            params(
                to="starter",
                title="Approved",
                message="Total {amount}, paid {paid}, tags {tags}, by {absent}.",
            ),
        ),
        service(
            "ST-0703",
            "createTask",
            params(title="Review {rec.label}", to="owner", description="Of {business_key}: {rec}"),
            govtic__result="task",
        ),
    )
    instance = begin(starter, process, business_key="K1", variables=CASE)
    assert instance.state == "COMPLETED"
    notice = Notification.objects.get(dedup_key__startswith="bpms-notify:")
    assert (notice.title, notice.message) == ("Approved", 'Total 4, paid true, tags ["a"], by .')
    task = Task.objects.get(pk=instance.variables["task"])
    assert (task.title, task.description) == ("Review L", 'Of K1: {"label":"L","n":7}')


def test_a_text_value_that_computes_to_a_bad_result_is_the_error_service(actors, process):
    deploy(actors, process, service("ST-0702", "notify", params(to="owner", title="=1 / 0")))
    found = incident(begin(actors[0], process))
    assert (found.kind, found.message) == ("SERVICE", "This expression cannot be evaluated: division by zero")


def test_filled_text_keeps_the_bounds_of_an_expression(actors, process):
    deploy(actors, process, service("ST-0702", "set", params(both="{big}{big}")))
    found = incident(begin(actors[0], process, variables={"big": "x" * 6000}))
    assert (found.kind, found.message) == ("SERVICE", "Texts and lists are limited to 10,000 items.")


def test_notify_reaches_the_starter_a_role_and_an_expression(actors, process, user_factory):
    owner, starter = actors
    clerk = user_factory(unit=process.unit)  # a person of the unit line, as a recipient must be
    role = AccessRole.objects.get(pk="BPM_TEST")
    deploy(
        actors,
        process,
        service("ST-0702", "notify", params(to="starter", title="Case {business_key}", message="Look")),
        service("ST-0703", "notify", params(to=f"role:{role.id}", title="Team")),
        service("ST-0704", "notify", params(to="=clerk", title="Yours")),
    )
    instance = begin(starter, process, variables={"clerk": clerk.pk}, business_key="K1")
    assert instance.state == "COMPLETED"
    sent = Notification.objects.filter(dedup_key__startswith="bpms-notify:")
    by_title = {(n.title, n.recipient_id) for n in sent}
    assert by_title == {
        ("Case K1", starter.pk),
        ("Team", owner.pk),
        ("Team", starter.pk),
        ("Yours", clerk.pk),
    }
    notice = sent.get(title="Case K1")
    assert notice.message == "Look" and notice.link == engine.instance_url(instance)
    assert notice.dedup_key == f"bpms-notify:{instance.tokens.get(element_id='ST-0702').pk}:{starter.pk}"

    sent.delete()
    begin(starter, process, variables={"clerk": clerk.pk}, is_test=True)
    assert {(n.title, n.recipient_id) for n in sent.all()} == {
        ("Case ", starter.pk),
        ("Team", starter.pk),
        ("Yours", starter.pk),
    }


def test_a_notice_leads_each_recipient_where_they_may_go(actors, process, user_factory):
    """The instance page for whoever reads the process; the request for its requester, who reads no process
    but may open their request; nowhere for whoever may open neither, as the instance page would answer 404."""
    owner = actors[0]
    notified = AccessRole.objects.create(code="NOTIFIED", name="Notified")
    reads_tasks = AccessRole.objects.create(code="TASK_READER", name="Task reader")
    reads_tasks.capabilities.add(Capability.objects.get(code="management.tasks.read"))
    requester, outsider = user_factory(role=None), user_factory(role=None)
    for person, role in (
        (owner, notified),
        (requester, notified),
        (requester, reads_tasks),
        (outsider, notified),
    ):
        RoleAssignment.objects.create(user=person, role=role, unit=process.unit)
    deploy(actors, process, service("ST-0702", "notify", params(to=f"role:{notified.id}", title="Granted")))
    request = Task.objects.create(unit=process.unit, assignee=requester, title="Access request")
    instance = begin(owner, process, about=request)
    notices = Notification.objects.filter(dedup_key__startswith="bpms-notify:")
    assert dict(notices.values_list("recipient_id", "link")) == {
        owner.pk: engine.instance_url(instance),
        requester.pk: reverse("management:task-detail", args=[request.pk]),
        outsider.pk: "",
    }


def test_notify_tells_its_recipients_only_once_its_job_commits(
    actors, process, django_capture_on_commit_callbacks
):
    """The job holds the graph lock until it commits: its up to 50 notices wait for the commit, outside it."""
    starter = actors[1]
    deploy(actors, process, service("ST-0702", "notify", params(to="starter", title="Look")))
    instance = engine.start(starter, process)
    load_handlers()
    with django_capture_on_commit_callbacks() as after_commit:  # the job, not yet committed
        handlers["bpms.signal"](BackgroundJob.objects.get(job_type="bpms.signal").payload)
    notices = Notification.objects.filter(dedup_key__startswith="bpms-notify:")
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and not notices.exists()
    for callback in after_commit:
        callback()
    assert [notice.recipient for notice in notices] == [starter]


def test_create_task_opens_a_module_task_and_a_test_run_only_pretends(actors, process):
    owner, starter = actors
    deploy(
        actors,
        process,
        service(
            "ST-0702",
            "createTask",
            params(title="Call {business_key}", to="starter", description="Details", due_in="P2D"),
            govtic__result="task",
        ),
    )
    instance = begin(starter, process, business_key="K1")
    assert instance.state == "COMPLETED"
    task = Task.objects.get(pk=instance.variables["task"])
    assert (task.title, task.description, task.assignee, task.unit, task.origin, task.created_by) == (
        "Call K1",
        "Details",
        starter,
        process.unit,
        "MODULE",
        owner,
    )
    assert task.due_date == WorkCalendar.institutional().add(timezone.localdate(), 2)
    assert not task.source_type

    tasks = Task.objects.count()
    trial = begin(starter, process, business_key="K2", is_test=True)
    assert trial.variables["task"] == {"dry_run": True} and Task.objects.count() == tasks


@pytest.mark.parametrize(
    ("action", "inner"),
    [("notify", params(to="=who", title="Hi")), ("createTask", params(to="=who", title="T"))],
)
def test_notify_and_create_task_refuse_a_person_outside_the_unit_line(
    actors, process, user_factory, other_unit, action, inner
):
    outsider = user_factory(unit=other_unit)  # holds a role, but in a sibling unit
    deploy(actors, process, service("ST-0702", action, inner))
    found = incident(begin(actors[0], process, variables={"who": outsider.pk}))
    assert (found.kind, found.message) == (
        "SERVICE",
        "This user isn't an active person of this process's units.",
    )
    assert not Notification.objects.filter(recipient=outsider).exists()
    assert not Task.objects.filter(assignee=outsider).exists()


@pytest.mark.parametrize("who", ["reader", "inactive owner"])
def test_create_task_gives_no_task_to_someone_who_cannot_carry_out_tasks_in_its_unit(
    actors, process, user_factory, who
):
    """As for a process task, the person must be active and carry out tasks in the task unit: one who only reads
    tasks there, whom ``create_task`` would take as the assignee, makes the action fail, and so does an owner
    no longer active, each with a plain reason."""
    owner, starter = actors
    reader = user_factory(unit=process.unit)  # a role in the process unit, but no tasks to carry out
    to = "=who" if who == "reader" else "owner"
    deploy(actors, process, service("ST-0702", "createTask", params(to=to, title="T")))
    if who == "inactive owner":
        get_user_model().objects.filter(pk=owner.pk).update(is_active=False)
    tasks = Task.objects.count()
    found = incident(begin(starter, process, variables={"who": reader.pk}))
    refusal = {
        "reader": f"The person this task goes to can't carry out tasks in {process.unit}: grant them that "
        "right, then Retry.",
        "inactive owner": "The person responsible must be active.",
    }[who]
    assert (found.kind, found.element_id, found.message) == ("SERVICE", "ST-0702", refusal)
    assert Task.objects.count() == tasks


def test_a_test_run_resolves_the_recipients_of_a_notify_but_tells_only_its_starter(
    actors, process, user_factory, other_unit
):
    """A pilot fails where a real run would; when it does not, only the starter is told."""
    starter = actors[1]
    deploy(actors, process, service("ST-0702", "notify", params(to="=who", title="Hi")))
    outsider = user_factory(unit=other_unit)  # holds a role, but in a sibling unit
    refused = incident(begin(starter, process, variables={"who": outsider.pk}, is_test=True))
    assert (refused.kind, refused.message) == (
        "SERVICE",
        "This user isn't an active person of this process's units.",
    )
    notices = Notification.objects.filter(dedup_key__startswith="bpms-notify:")
    assert not notices.exists()
    clerk = user_factory(unit=process.unit)
    assert begin(starter, process, variables={"who": clerk.pk}, is_test=True).state == "COMPLETED"
    assert [notice.recipient for notice in notices] == [starter]


def test_a_create_task_unit_that_left_the_unit_line_is_a_service_fault(actors, process, unit, other_unit):
    other_unit.parent = unit  # below the process unit: in its line when the model is approved
    other_unit.save()
    deploy(
        actors,
        process,
        service("ST-0702", "createTask", params(title="T", to="owner", unit=str(other_unit.pk))),
    )
    OrganizationUnit.objects.filter(pk=other_unit.pk).update(parent=None)  # units move after approval
    tasks = Task.objects.count()
    found = incident(begin(actors[0], process))
    assert (found.kind, found.element_id) == ("SERVICE", "ST-0702")
    assert found.message == "This task's unit is no longer in the process's units."
    assert Task.objects.count() == tasks


@pytest.mark.parametrize(("action", "status"), [("done", "DONE"), ("cancel", "CANCELLED")])
def test_update_record_moves_the_task_the_instance_is_about(actors, process, action, status):
    owner = actors[0]
    deploy(
        actors,
        process,
        service("ST-0702", "updateRecord", params(action=action, justification="By the process")),
        task_start=True,
    )
    subject = work.create_task(actor=owner, title="Subject", assignee=owner, unit=process.unit)
    trial = begin(owner, process, about=subject, is_test=True)
    assert trial.state == "COMPLETED" and Task.objects.get(pk=subject.pk).status == "TODO"
    instance = begin(owner, process, about=subject)
    assert instance.state == "COMPLETED"
    assert Task.objects.get(pk=subject.pk).status == status


@pytest.mark.parametrize(("action", "status"), [("done", "DONE"), ("cancel", "CANCELLED")])
@pytest.mark.parametrize("held_by", ["requester", "pool"])
def test_update_record_closes_a_request_whoever_holds_it(
    actors, process, user_factory, held_by, action, status
):
    """A request is its requester's or a pool's, and here the process owner holds no task rights at all: the
    process still moves the task its instance is about, recorded as the owner's, with the process's own
    justification when the model gives none."""
    deploy(actors, process, service("ST-0702", "updateRecord", params(action=action)), task_start=True)
    owner = user_factory(role=None)
    m.ITProcess.objects.filter(pk=process.pk).update(owner=owner)
    holder = {"assignee": actors[1]} if held_by == "requester" else {"required_role_id": "BPM_TEST"}
    request = Task.objects.create(unit=process.unit, title="Access request", **holder)
    instance = begin(actors[1], process, about=request)
    assert instance.state == "COMPLETED" and not instance.incidents.exists()
    request.refresh_from_db()
    assert (request.status, request.status_note, request.updated_by) == (
        status,
        "Closed by the process BPM.",
        owner,
    )


@pytest.mark.parametrize(
    ("action", "elsewhere", "refusal"),
    [
        ("reopen", False, "Only completed task can be reopened."),
        ("done", True, "The record is outside the process unit and the units below it."),
    ],
)
def test_update_record_keeps_the_rules_of_the_task_workflow_and_the_reach_of_its_start(
    actors, process, other_unit, action, elsewhere, refusal
):
    """Only the permission and the performer checks give way: a move the task's state refuses, or of a task
    no longer in the process unit or a unit below it, where its event started the instance (units and tasks
    move), is the error SERVICE."""
    deploy(actors, process, service("ST-0702", "updateRecord", params(action=action)), task_start=True)
    unit = other_unit if elsewhere else process.unit
    request = Task.objects.create(unit=unit, title="Access request", assignee=actors[1])
    found = incident(begin(actors[1], process, about=request))
    assert (found.kind, found.message) == ("SERVICE", refusal)
    assert Task.objects.get(pk=request.pk).status == "TODO"


@pytest.mark.parametrize("boundary", [None, "ERR-0901", "any"])
def test_an_action_failing_is_the_error_service(actors, process, boundary):
    """A record that cannot be updated: caught by the task's own SERVICE or catch-all boundary, else
    a SERVICE incident."""
    owner = actors[0]
    deploy(
        actors,
        process,
        service("ST-0702", "updateRecord", params(action="done")),
        boundary=boundary,
        task_start=True,
    )
    instance = begin(owner, process)
    if boundary:
        assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0798")
        assert instance.tokens.get(element_id="ST-0702").state == "CANCELLED"
    else:
        assert instance.state == "RUNNING"
        found = incident(instance)
        assert (found.kind, found.element_id) == ("SERVICE", "ST-0702")
        assert found.message == "This service task updates only the task its process instance is about."


def test_a_failed_action_rolls_back_its_own_writes(actors, process):
    """The task is created, then its id overflows the variables: the savepoint drops the task."""
    deploy(
        actors,
        process,
        service("ST-0702", "createTask", params(title="T", to="owner"), govtic__result="task"),
    )
    tasks = Task.objects.count()
    instance = begin(actors[0], process, variables={"blob": "x" * (256 * 1024 - 30)})
    found = incident(instance)
    assert (found.kind, found.message) == ("SERVICE", "Process variables are limited to 256 KB.")
    assert Task.objects.count() == tasks and "task" not in instance.variables


# HTTPS calls ---------------------------------------------------------------------------------


def http(ident="ST-0702", **attributes):
    return service(
        ident,
        "http",
        params(case="{business_key}", amount="{amount}", kind="new"),
        govtic__connector="crm",
        govtic__path="/cases?kind=new",
        **attributes,
    )


def signed(request, target):
    """The signature a receiver computes from what it received: one line per field, then the body."""
    headers = request.headers
    lines = [
        request.method,
        target,
        *(headers[name] for name in ("X-GovTIC-Timestamp", "Idempotency-Key", "X-GovTIC-Process")),
    ]
    message = "".join(f"{line}\n" for line in lines).encode() + request.content
    return "sha256=" + hmac.new(b"s" * 32, message, hashlib.sha256).hexdigest()


def test_a_2xx_answer_fills_the_result_and_the_request_is_signed(actors, process, connector):
    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(actors[0], process, business_key="K1", variables={"amount": 3})
    sent = run_with(httpx.Response(201, json={"id": 7}))
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and instance.variables["answer"] == {"id": 7}
    request = sent.call_args.args[1]
    token = instance.tokens.get(element_id="ST-0702")
    assert (request.method, str(request.url)) == ("POST", "https://8.8.8.8/v1/cases?kind=new")
    assert request.headers["Host"] == "api.example" and request.extensions["sni_hostname"] == "api.example"
    assert json.loads(request.content) == {"case": "K1", "amount": 3, "kind": "new"}  # the number is one
    assert request.headers["Idempotency-Key"] == f"{instance.pk}:{token.pk}:0"
    assert request.headers["Accept-Encoding"] == "identity" and token.note == ""
    assert request.headers["X-GovTIC-Process"] == str(process.pk)
    # method, target, timestamp, key, process and body: a receiver checks what was asked, by whom and
    # which attempt, not only the body
    assert request.headers["X-GovTIC-Signature"] == signed(request, "/v1/cases?kind=new")
    assert BackgroundJob.objects.get(unique_key=f"bpms-http:{token.pk}:0").job_type == "bpms.http"


def test_the_signature_covers_the_encoded_path_httpx_sends(actors, process, connector):
    deploy(
        actors,
        process,
        service(
            "ST-0702",
            "http",
            params(case="{business_key}"),
            govtic__connector="crm",
            govtic__path="/cases/naïve?q=é&amp;r=1",
        ),
    )
    engine.start(actors[0], process)
    request = run_with(httpx.Response(204)).call_args.args[1]
    target = request.url.raw_path.decode("ascii")  # the request line, percent-encoded
    assert target == "/v1/cases/na%C3%AFve?q=%C3%A9&r=1"
    assert request.headers["X-GovTIC-Signature"] == signed(request, target)


def test_a_text_answer_is_kept_as_text(actors, process, connector):
    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(actors[0], process, variables={"amount": 1})
    run_with(httpx.Response(200, text="accepted"))
    instance.refresh_from_db()
    assert instance.variables["answer"] == "accepted"


def test_http_jobs_open_independent_request_transports(actors, process, connector):
    deploy(actors, process, http())
    first = engine.start(actors[0], process, variables={"amount": 1}, business_key="one")
    second = engine.start(actors[0], process, variables={"amount": 2}, business_key="two")
    sent = run_with(httpx.Response(204), httpx.Response(204))
    transports = [call.args[0] for call in sent.call_args_list]
    assert len(transports) == 2 and transports[0] is not transports[1]
    for instance in (first, second):
        instance.refresh_from_db()
        assert instance.state == "COMPLETED"


def test_a_500_is_caught_by_its_http_500_boundary(actors, process, connector):
    deploy(actors, process, http(), boundary="ERR-0902")
    instance = engine.start(actors[0], process, variables={"amount": 1})
    run_with(httpx.Response(500, text="down"))
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0798")


def test_a_404_without_boundary_is_an_incident_and_retry_calls_again(actors, process, connector):
    owner = actors[0]
    deploy(actors, process, http(govtic__result="answer"), boundary="ERR-0902")
    instance = engine.start(owner, process, variables={"amount": 1})
    run_with(httpx.Response(404, text="x" * 600))
    instance.refresh_from_db()
    found = incident(instance)
    assert (instance.state, found.kind) == ("RUNNING", "HTTP")
    assert found.details == {"status": 404, "response": "x" * 500}  # the answer stays with the operators
    assert found.message == "The call answered HTTP 404."
    # What reaches the owner's notice (and email) is the message alone.
    assert Notification.objects.get(dedup_key=f"bpms-incident:{found.pk}:{owner.pk}").message == found.message

    engine.retry(owner, found)
    sent = run_with(httpx.Response(200, json=[1]))
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and instance.variables["answer"] == [1]
    retried = instance.tokens.filter(element_id="ST-0702").order_by("created_at").last()
    assert sent.call_args.args[1].headers["Idempotency-Key"] == f"{instance.pk}:{retried.pk}:1"


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("timeout"), RuntimeError("boom")])
def test_a_failed_call_never_raises_from_its_job(actors, process, connector, failure):
    deploy(actors, process, http())
    instance = engine.start(actors[0], process, variables={"amount": 1})
    run_with(failure)
    instance.refresh_from_db()
    found = incident(instance)
    assert found.kind == "HTTP" and found.details["status"] is None
    assert BackgroundJob.objects.get(job_type="bpms.http").result == {"status": None}


def test_a_redirect_is_not_followed(actors, process, connector):
    deploy(actors, process, http())
    instance = engine.start(actors[0], process, variables={"amount": 1})
    sent = run_with(httpx.Response(302, headers={"Location": "https://other.example/"}))
    instance.refresh_from_db()
    assert sent.call_count == 1 and incident(instance).details["status"] == 302


@pytest.mark.parametrize(
    "content",
    [b"x" * (64 * 1024 + 1), iter([b"x" * 40_000, b"x" * 40_000])],
    ids=["declared length", "streamed"],
)
def test_an_answer_over_64_kb_is_refused(actors, process, connector, content):
    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(actors[0], process, variables={"amount": 1})
    run_with(httpx.Response(200, content=content))
    instance.refresh_from_db()
    assert incident(instance).message == "The call failed: The response exceeds 64 KB."
    assert "answer" not in instance.variables


def test_a_job_run_again_after_marking_its_attempt_does_not_send_it_again(actors, process, connector):
    """A worker that died (or lost its lease) after marking the attempt may have sent it: the re-run
    reports that instead of sending, and only an explicit retry sends a new attempt."""
    owner = actors[0]
    deploy(actors, process, http())
    instance = engine.start(owner, process, variables={"amount": 1})
    marked = []

    def answer(transport, request):
        marked.append(instance.tokens.get(element_id="ST-0702").note)
        return streamed(httpx.Response(200))

    load_handlers()
    for job_type in ("bpms.signal", "bpms.http"):  # the start step, then this call's job (run by hand)
        job = BackgroundJob.objects.get(job_type=job_type)
        BackgroundJob.objects.filter(pk=job.pk).update(status=JobStatus.SUCCEEDED)
        if job_type == "bpms.signal":
            handlers[job_type](job.payload)
    resolver, transport = network()
    with resolver, transport as sent:
        sent.side_effect = answer
        handlers["bpms.http"](job.payload)  # the first run: marked, then sent (its result is lost)
        BackgroundJob.objects.filter(unique_key__startswith="bpms-http-done:").delete()
        assert handlers["bpms.http"](job.payload) == {"status": None}  # the re-run sends nothing
    assert marked == ["sending:0"] and sent.call_count == 1
    run_jobs()
    instance.refresh_from_db()
    found = incident(instance)
    assert (
        found.message == "The call failed: The call may have been received; check the receiver, then retry."
    )

    engine.retry(owner, found)
    sent = run_with(httpx.Response(200))
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and sent.call_args.args[1].headers["Idempotency-Key"].endswith(":1")


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_overlapping_http_attempts_send_once_and_keep_the_winners_result(
    actors, process, connector, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, current_thread

    from django.db import connections

    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(actors[0], process, variables={"amount": 1})
    load_handlers()
    handlers["bpms.signal"](BackgroundJob.objects.get(job_type="bpms.signal").payload)
    job = BackgroundJob.objects.get(job_type="bpms.http")
    both_read = Barrier(2)
    queryset_type = type(ProcessToken.objects.all())
    original_get = queryset_type.get

    def synchronized_read(queryset, *args, **kwargs):
        result = original_get(queryset, *args, **kwargs)
        if queryset.model is ProcessToken and current_thread().name.startswith("http-replay"):
            assert result.note == ""
            both_read.wait(timeout=20)
        return result

    monkeypatch.setattr(queryset_type, "get", synchronized_read)

    def execute():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET statement_timeout = '20s'")
            return engine.http_call(job.payload)
        finally:
            connections.close_all()

    resolver, transport = network(httpx.Response(200, json={"accepted": True}))
    with (
        resolver,
        transport as sent,
        ThreadPoolExecutor(max_workers=2, thread_name_prefix="http-replay") as pool,
    ):
        attempts = [pool.submit(execute) for _ in range(2)]
        outcomes = [attempt.result(timeout=35) for attempt in attempts]
    assert sent.call_count == 1
    assert {tuple(outcome.items()) for outcome in outcomes} == {(("status", 200),), (("skipped", True),)}
    result = BackgroundJob.objects.get(unique_key__startswith="bpms-http-done:")
    assert result.payload["status"] == 200
    # The winner advances the process; the stale worker cannot turn its success into an incident.
    BackgroundJob.objects.filter(pk=job.pk).update(status=JobStatus.SUCCEEDED)
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and instance.variables["answer"] == {"accepted": True}
    assert not instance.incidents.exists()


def test_a_call_cancelled_before_its_marker_is_not_sent(actors, process, connector):
    owner = actors[0]
    deploy(actors, process, http())
    instance = engine.start(owner, process, variables={"amount": 1})
    load_handlers()
    handlers["bpms.signal"](BackgroundJob.objects.get(job_type="bpms.signal").payload)
    job = BackgroundJob.objects.get(job_type="bpms.http")
    stale = ProcessToken.objects.select_related("instance__deployment", "instance__process").get(
        pk=job.payload["token"]
    )
    engine.cancel(owner, instance, reason="Stop")  # after the job read its token, before the marker
    resolver, transport = network()
    with (
        resolver,
        transport as sent,
        patch.object(ProcessToken.objects, "select_related", return_value=Mock(get=Mock(return_value=stale))),
    ):
        assert engine.http_call(job.payload) == {"skipped": True}
    assert not sent.called and ProcessToken.objects.get(pk=stale.pk).note == ""


def test_a_token_cancelled_mid_call_drops_its_marker(actors, process, connector):
    owner = actors[0]
    deploy(actors, process, http())
    instance = engine.start(owner, process, variables={"amount": 1})
    load_handlers()
    handlers["bpms.signal"](BackgroundJob.objects.get(job_type="bpms.signal").payload)
    token = instance.tokens.get(element_id="ST-0702")
    ProcessToken.objects.filter(pk=token.pk).update(note="sending:0")  # the call is in flight
    engine.cancel(owner, instance, reason="Stop")
    token.refresh_from_db()
    assert (token.state, token.note) == ("CANCELLED", "")


def test_a_slow_drip_answer_stops_at_the_total_deadline(actors, process, connector):
    deploy(actors, process, http())
    instance = engine.start(actors[0], process, variables={"amount": 1})
    with patch("governance.services.bpms_engine.monotonic", side_effect=itertools.count(0, 6)):
        run_with(httpx.Response(200, content=iter([b"a", b"b", b"c"])))
    instance.refresh_from_db()
    assert incident(instance).message == "The call failed: The call took longer than 10 seconds."


def test_a_connector_outside_the_process_unit_line_is_refused_at_send(actors, process, connector, other_unit):
    deploy(actors, process, http())
    connector.unit = other_unit
    connector.save()
    instance = engine.start(actors[0], process, variables={"amount": 1})
    sent = run_with()
    instance.refresh_from_db()
    assert not sent.called and "no longer belongs to the process unit" in incident(instance).message


def test_the_modeler_offers_only_the_connectors_of_the_process_unit(
    actors, process, connector, other_unit, unit
):
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    ProcessConnector.objects.create(code="hq", name="HQ", unit=root, base_url=ORIGIN, secret="s" * 32)
    ProcessConnector.objects.create(code="adm", name="ADM", unit=other_unit, base_url=ORIGIN, secret="s" * 32)
    assert execution_choices(actors[0], process)["connectors"] == [["crm", "CRM"]]


def test_a_connector_of_a_unit_above_is_refused_at_send(actors, process, connector, unit):
    """A deployment approved when the connector was the unit's: it moves up, and the call is refused."""
    deploy(actors, process, http())
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    connector.unit = root
    connector.save()
    instance = engine.start(actors[0], process, variables={"amount": 1})
    sent = run_with()
    instance.refresh_from_db()
    assert not sent.called and "no longer belongs to the process unit." in incident(instance).message


@pytest.mark.parametrize("action", ["=['done']", "{tags}", "{decision}", "=upper(decision)", "{absent}"])
def test_an_update_record_action_that_is_no_task_action_at_run_time_is_the_error_service(
    actors, process, action
):
    """Approval checks a plain action; one computed or filled in from the case is checked as the step runs."""
    owner = actors[0]
    deploy(actors, process, service("ST-0702", "updateRecord", params(action=action)), task_start=True)
    subject = work.create_task(actor=owner, title="Subject", assignee=owner, unit=process.unit)
    instance = begin(owner, process, about=subject, variables={"tags": ["done"], "decision": "finish"})
    found = incident(instance)
    assert (found.kind, found.message) == (
        "SERVICE",
        "Choose the task action: start, wait, block, done, cancel or reopen.",
    )


@pytest.mark.parametrize(("action", "decision"), [("{decision}", "done"), ("=lower(decision)", "DONE")])
def test_an_update_record_action_can_come_from_the_case(actors, process, action, decision):
    owner = actors[0]
    deploy(actors, process, service("ST-0702", "updateRecord", params(action=action)), task_start=True)
    subject = work.create_task(actor=owner, title="Subject", assignee=owner, unit=process.unit)
    instance = begin(owner, process, about=subject, variables={"decision": decision})
    assert instance.state == "COMPLETED" and Task.objects.get(pk=subject.pk).status == "DONE"


def test_a_disabled_connector_calls_nothing(actors, process, connector):
    deploy(actors, process, http())
    connector.enabled = False
    connector.save()
    instance = engine.start(actors[0], process, variables={"amount": 1})
    sent = run_with()
    instance.refresh_from_db()
    assert not sent.called and incident(instance).message.startswith(
        "The call failed: The connector is disabled"
    )


def test_an_origin_outside_the_allowlist_is_refused_at_save_and_at_send(
    actors, process, connector, settings, unit
):
    outside = ProcessConnector(
        code="other", name="Other", unit=unit, base_url="https://other.example", secret="s" * 32
    )
    with pytest.raises(ValidationError) as refused:
        outside.full_clean()
    # In plain words: the setting names are for the administrators, in the docs.
    assert refused.value.message_dict["base_url"] == [
        "Calls to this address are not allowed; ask the platform administrator to allow it."
    ]
    moved = ProcessConnector.objects.get(pk=connector.pk)
    moved.base_url = "https://other.example"  # a changed destination is vetted as a new one
    with pytest.raises(ValidationError) as changed:
        moved.full_clean()
    assert "base_url" in changed.value.message_dict
    deploy(actors, process, http())
    settings.BPMS_ALLOWED_ORIGINS = set()
    instance = engine.start(actors[0], process, variables={"amount": 1})
    sent = run_with()
    instance.refresh_from_db()
    assert (
        not sent.called
        and incident(instance).message == "The call failed: HTTPS destination is not approved."
    )


def test_a_test_run_calls_nothing(actors, process, connector):
    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(actors[0], process, variables={"amount": 1}, is_test=True)
    sent = run_with()
    instance.refresh_from_db()
    assert not sent.called and instance.state == "COMPLETED"
    assert instance.variables["answer"] == {"dry_run": True}


def test_a_send_through_a_connector_posts_the_message(actors, process, connector):
    deploy(
        actors,
        process,
        element(
            "sendTask",
            "SD-0702",
            params(note="hello"),
            messageRef="MSG-0903",
            govtic__connector="crm",
            govtic__correlation="'C-' + business_key",
        ),
    )
    instance = engine.start(actors[0], process, business_key="K1")
    sent = run_with(httpx.Response(202))
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    request = sent.call_args.args[1]
    assert str(request.url) == "https://8.8.8.8/v1"
    assert json.loads(request.content) == {
        "note": "hello",
        "message": "Case opened",
        "correlation_key": "C-K1",
    }


# Connector pages -----------------------------------------------------------------------------


def manager(user_factory):
    """A person managing processes everywhere (a global grant)."""
    return user_factory(role="BPM_TEST", unit=None)


def test_connector_pages_create_and_edit_without_showing_the_secret(
    process, client, user_factory, actors, settings, unit, other_unit
):
    settings.BPMS_ALLOWED_ORIGINS = {ORIGIN}
    user = manager(user_factory)
    client.force_login(user)
    secret = "k" * 40
    response = client.post(
        reverse("management:process-connector-create"),
        {
            "code": "crm",
            "name": "CRM",
            "unit": unit.pk,
            "base_url": f"{ORIGIN}/v1",
            "secret": secret,
            "enabled": "on",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    connector = ProcessConnector.objects.get(code="crm")
    assert connector.secret == secret and connector.enabled
    assert execution_choices(user, process)["connectors"] == [
        ["crm", "CRM"]
    ]  # the modeler's connector select

    listing = client.get(reverse("management:process-connector-list")).content.decode()
    edit_url = reverse("management:process-connector-edit", args=[connector.pk])
    edit = client.get(edit_url)
    page = edit.content.decode()
    assert "CRM" in listing and secret not in listing and secret not in page
    # The destination is the connector's identity: its code, unit and URL are shown but never change
    # (a new connector is the way to move it), and a blank secret keeps the stored one.
    assert {name for name, field in edit.context["form"].fields.items() if field.disabled} == {
        "code",
        "unit",
        "base_url",
    }

    response = client.post(
        edit_url, {"name": "CRM v2", "unit": other_unit.pk, "base_url": f"{ORIGIN}/v2", "secret": ""}
    )
    assert response.status_code == 302
    connector.refresh_from_db()
    assert (connector.name, connector.code, connector.unit, connector.base_url) == (
        "CRM v2",
        "crm",
        unit,
        f"{ORIGIN}/v1",
    )
    assert (connector.secret, connector.enabled) == (secret, False)
    assert execution_choices(user, process)["connectors"] == []
    changed = "WORKFLOW_BPMS_CONNECTOR_SECRET_CHANGED"
    assert not AuditEvent.objects.filter(action=changed).exists()  # a blank secret changes nothing

    # A new secret is its own audit event (the generic trail masks every secret), a repeated one is not.
    renewed = "n" * 40
    client.post(edit_url, {"name": "CRM v2", "secret": renewed, "enabled": "on"})
    client.post(edit_url, {"name": "CRM v3", "secret": renewed, "enabled": "on"})
    connector.refresh_from_db()
    assert (connector.name, connector.secret, connector.enabled) == ("CRM v3", renewed, True)
    event = AuditEvent.objects.get(action=changed)
    assert (event.object_type, event.object_id, event.actor) == (
        "governance.processconnector",
        str(connector.pk),
        user,
    )
    trail = str(list(AuditEvent.objects.filter(object_id=str(connector.pk)).values()))
    assert secret not in trail and renewed not in trail

    refused = client.post(
        reverse("management:process-connector-create"),
        {"code": "x", "name": "X", "unit": unit.pk, "base_url": "https://other.example", "secret": secret},
    )
    assert refused.status_code == 200 and not ProcessConnector.objects.filter(code="x").exists()


def test_the_create_page_offers_a_generated_secret_to_copy_and_the_edit_page_never_shows_one(
    client, user_factory, connector
):
    client.force_login(manager(user_factory))
    create = reverse("management:process-connector-create")
    secret = client.get(create).context["form"]["secret"]
    generated = secret.value()
    assert len(generated) == 43 and generated != client.get(create).context["form"]["secret"].value()
    assert secret.field.widget.input_type == "text" and f'value="{generated}"' in str(secret)  # to copy
    assert secret.help_text == "Copy it now and configure it in the other system; it won't be shown again."
    edit = client.get(reverse("management:process-connector-edit", args=[connector.pk])).context["form"]
    assert edit["secret"].field.widget.input_type == "password" and "value=" not in str(edit["secret"])


@pytest.mark.parametrize("state", ["unit deactivated", "origin withdrawn"])
def test_a_connector_can_still_be_disabled_and_have_its_secret_rotated(
    client, user_factory, connector, unit, settings, state
):
    """The unit and the URL are read-only on the edit page; neither may stop the page from saving the rest."""
    if state == "unit deactivated":
        OrganizationUnit.objects.filter(pk=unit.pk).update(active=False)
    else:
        settings.BPMS_ALLOWED_ORIGINS = set()  # each call checks the origin again
    client.force_login(manager(user_factory))
    edit_url = reverse("management:process-connector-edit", args=[connector.pk])
    assert f'value="{unit.pk}" selected' in client.get(edit_url).content.decode()  # still shown as its unit
    renewed = "n" * 40
    assert client.post(edit_url, {"name": "CRM", "secret": renewed, "enabled": "on"}).status_code == 302
    assert client.post(edit_url, {"name": "CRM", "secret": ""}).status_code == 302  # enabled left out: off
    connector.refresh_from_db()
    assert (connector.secret, connector.enabled, connector.unit, connector.base_url) == (
        renewed,
        False,
        unit,
        f"{ORIGIN}/v1",
    )
    assert AuditEvent.objects.filter(action="WORKFLOW_BPMS_CONNECTOR_SECRET_CHANGED").count() == 1


def test_connector_pages_need_the_global_process_manage_capability(client, actors, connector):
    client.force_login(actors[0])  # manages processes in its unit only
    for url in (
        reverse("management:process-connector-list"),
        reverse("management:process-connector-create"),
        reverse("management:process-connector-edit", args=[connector.pk]),
    ):
        assert client.get(url).status_code == 403


def test_the_modeler_offers_units_and_processes_of_the_process_unit_line(actors, process, unit, other_unit):
    from core.models import RoleAssignment
    from governance import models as m
    from tests.support.bpm import another

    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    below = OrganizationUnit.objects.create(code="LOW", name="Below", parent=unit)
    OrganizationUnit.objects.filter(pk__in=[unit.pk, other_unit.pk]).update(parent=root)  # siblings
    assignment = actors[0].role_assignments.get()
    RoleAssignment.objects.create(user=actors[0], role=assignment.role, unit=root)  # reaches them all
    for code, where in (("SIB", other_unit), ("DEEP", below), ("TOP", root)):
        m.ITProcess.objects.filter(pk=another(process, code).pk).update(unit=where)
    choices = execution_choices(actors[0], process)
    assert {pk for pk, _label in choices["units"]} == {str(root.pk), str(unit.pk), str(below.pk)}
    assert [code for code, _label in choices["processes"]] == ["BPM", "DEEP", "TOP"]


def test_the_modeler_offers_people_template_fields_waited_messages_and_operable_processes(
    actors, process, unit, other_unit, user_factory
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.forms import picker_label
    from governance import models as m
    from tests.support.bpm import another
    from tests.support.bpms import process_editor
    from work.models import TaskFieldDefinition, TaskTemplate

    below = OrganizationUnit.objects.create(code="LOW", name="Below", parent=unit)
    deep = user_factory(role="BPM_TEST", unit=below)  # in the unit line
    outsider = user_factory(role="BPM_TEST", unit=other_unit)
    editor = process_editor(user_factory, unit)  # in the line, but carries out no tasks
    template = TaskTemplate.objects.create(name="Approval")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    TaskFieldDefinition.objects.create(template=template, key="old", label="Old", active=False)
    retired = TaskTemplate.objects.create(name="Retired", active=False)
    TaskFieldDefinition.objects.create(template=retired, key="note", label="Note")
    # The live version of TGT waits for "paid"; its record-event start takes no message by name.
    adopt(
        actors,
        another(process, "TGT"),
        definitions(
            chain(
                ("startEvent", "SE-0711"),
                element("receiveTask", "RC-0712", messageRef="MSG-0001", govtic__correlation="ref"),
                ("endEvent", "EE-0713"),
            )
            + chain(
                element(
                    "startEvent",
                    "SE-0714",
                    '<bpmn:conditionalEventDefinition id="CED_1" />',
                    govtic__trigger="created",
                    govtic__objectType="work.task",
                ),
                ("endEvent", "EE-0715"),
            ),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        ),
    )
    # Processes of the line the owner (actors[0]) cannot operate are not offered: approval refuses them.
    m.ITProcess.objects.filter(pk=another(process, "ALN").pk).update(owner=actors[1], unit=below)
    m.ITProcess.objects.filter(pk=another(process, "MAT").pk).update(owner=actors[1])

    choices = execution_choices(actors[0], process)
    assert set(choices) == {
        *("roles", "task_roles", "capabilities", "templates", "fields", "units", "users", "positions"),
        *("processes", "messages", "connectors", "task_actions", "events"),
    }
    # A task goes to a role whose holders carry out tasks (not Reader, Auditor nor Administrator); a notice
    # may go to any role.
    roles, task_roles = ({code for code, _label in choices[key]} for key in ("roles", "task_roles"))
    builtin = {role.code: str(role.id) for role in AccessRole.objects.all()}
    assert {builtin[code] for code in ("VIEWER", "AUDITOR", "ADMIN")} <= roles - task_roles
    assert {builtin[code] for code in ("EDITOR", "GOVERNANCE_MANAGER", "BPM_TEST")} <= task_roles <= roles
    offered = dict(choices["users"])  # with global role holders, such as the planner ``adopt`` creates
    assert {str(actors[0].pk), str(actors[1].pk), str(deep.pk)} <= set(offered)
    assert str(outsider.pk) not in offered and str(editor.pk) not in offered
    assert offered[str(deep.pk)] == picker_label(deep)
    assert choices["fields"][str(template.pk)] == [["approved", "Approved", "CHOICE", ["yes", "no"]]]
    assert str(retired.pk) not in choices["fields"]
    assert choices["messages"] == {"TGT": ["paid"]}
    assert [code for code, _label in choices["processes"]] == ["BPM", "MAT", "TGT"]
    assert choices["task_actions"] == [
        ["start", "Start / resume"],
        ["wait", "Wait"],
        ["block", "Block"],
        ["done", "Finish"],
        ["cancel", "Cancel"],
        ["reopen", "Reopen"],
    ]
    # Each record type of the catalog with its moments, its state fields (each value labelled), its date
    # fields, and the day offsets of date events.
    events = choices["events"]
    assert set(events["types"]) == set(CATALOG) and events["offsets"] == list(OFFSETS)
    task = events["types"]["work.task"]
    assert (task["label"], task["moments"]) == ("Task", ["created", "received", "delivered", "milestone"])
    assert (
        task["states"]["status"]["label"] == "Status"
        and ["DONE", "Completed"] in task["states"]["status"]["values"]
    )
    assert task["dates"] == {"due_date": "Due date", "deadline": "Deadline"}
    assert events["types"]["governance.contract"]["moments"] == ["created"]  # no person receives a contract

    # The owner's rights are read once, not once per process.
    with CaptureQueriesContext(connection) as few:
        execution_choices(actors[0], process)
    for code in ("MA2", "MA3", "MA4"):
        m.ITProcess.objects.filter(pk=another(process, code).pk).update(owner=actors[1])
    with CaptureQueriesContext(connection) as more:
        assert len(execution_choices(actors[0], process)["processes"]) == 6
    assert len(more.captured_queries) == len(few.captured_queries)


def test_a_suspended_instance_sends_its_call_only_once_resumed(actors, process, connector):
    owner = actors[0]
    deploy(actors, process, http(govtic__result="answer"))
    instance = engine.start(owner, process, business_key="K1", variables={"amount": 3})
    start = BackgroundJob.objects.get(job_type="bpms.signal", status="PENDING")
    engine.signal(start.payload)  # the step is entered and its call queued
    BackgroundJob.objects.filter(pk=start.pk).update(status="SUCCEEDED")
    engine.suspend(owner, instance, reason="Hold")
    resolver, transport = network()
    with resolver, transport as sent:
        run_jobs()
    instance.refresh_from_db()
    assert not sent.called and instance.state == "SUSPENDED"
    assert [entry["kind"] for entry in instance.deferred] == ["call"]
    engine.resume(owner, instance, reason="Go on")
    run_with(httpx.Response(201, json={"id": 7}))
    instance.refresh_from_db()
    assert instance.state == "COMPLETED" and instance.variables["answer"] == {"id": 7}
