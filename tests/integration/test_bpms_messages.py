import json
from xml.sax.saxutils import quoteattr

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.jobs import handlers
from core.models import AuditEvent, BackgroundJob, Role, RoleAssignment
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.access_tokens import bearer, service_token
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, process_editor, run_jobs, timer
from tests.support.bpms import clock as _fixture_clock
from work import services as work
from work.models import Task

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db

MESSAGES = '<bpmn:message id="MSG-0001" name="paid" /><bpmn:message id="MSG-0002" name="shipped" />'


def deploy(actors, process, *parts):
    return adopt(actors, process, definitions("".join(parts), root=MESSAGES))


def message(ident, ref="MSG-0001"):
    return f'<bpmn:messageEventDefinition id="MED_{ident[-4:]}" messageRef="{ref}" />'


def catch(ident, ref="MSG-0001", **attributes):
    return element("intermediateCatchEvent", ident, message(ident, ref), **attributes)


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def deliver(process, name, key, payload=None):
    result = engine.correlate(None, process, name=name, key=key, payload=payload or {})
    run_jobs()
    return result


def states(instance):
    instance.refresh_from_db()
    return {token.element_id: token.state for token in instance.tokens.all()}


def refusal(process, name, key):
    with pytest.raises(ValidationError) as caught:
        engine.correlate(None, process, name=name, key=key, payload={})
    return caught.value.code


def test_a_receive_task_and_a_catch_event_take_their_messages_by_business_key_or_expression(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0601"),
            element("receiveTask", "RC-0602", messageRef="MSG-0001"),
            catch("IC-0603", "MSG-0002", govtic__correlation="order"),
            ("endEvent", "EE-0604"),
        ),
    )
    instance = begin(owner, process, business_key="CASE-1", variables={"order": 42})
    waiting = instance.tokens.get(element_id="RC-0602")
    assert (waiting.state, waiting.wait) == ("WAITING", "EVENT")
    subscription = instance.subscriptions.get()
    assert (subscription.kind, subscription.message_name, subscription.correlation) == (
        "MESSAGE",
        "paid",
        "CASE-1",
    )
    assert refusal(process, "paid", "CASE-2") == "missing"
    assert deliver(process, "paid", "CASE-1", {"amount": 10}) == {
        "instance": str(instance.pk),
        "started": False,
    }
    assert (
        states(instance)["RC-0602"] == "DONE"
        and not BackgroundJob.objects.filter(unique_key__startswith="bpms-msg:").exists()
    )  # without an idempotency key the delivery job has no key
    assert instance.subscriptions.get(element_id="IC-0603").correlation == "42"
    assert refusal(process, "shipped", "CASE-1") == "missing"
    deliver(process, "shipped", "42", {"carrier": "Post"})
    instance.refresh_from_db()
    assert (instance.state, instance.variables) == (
        "COMPLETED",
        {"order": 42, "amount": 10, "carrier": "Post"},
    )
    assert not instance.subscriptions.filter(active=True).exists()


def test_an_accepted_message_is_recorded_with_its_name_and_never_its_payload(actors, process):
    owner = actors[0]
    deploy(actors, process, chain(("startEvent", "SE-0661"), catch("IC-0662"), ("endEvent", "EE-0663")))
    instance = begin(owner, process, business_key="TAXPAYER-4411")
    message = {"name": "paid", "key": "TAXPAYER-4411", "payload": {"card": "CARD-9021"}}
    first = engine.correlate(owner, process, idempotency_key="K-1", **message)
    run_jobs()
    accepted = AuditEvent.objects.filter(action="WORKFLOW_BPMS_MESSAGE_ACCEPTED")
    event = accepted.get()
    assert (event.object_type, event.object_id, event.actor, event.metadata) == (
        "governance.processinstance",
        str(instance.pk),
        owner,
        {"message": "paid"},
    )
    assert engine.correlate(owner, process, idempotency_key="K-1", **message) == first
    assert accepted.count() == 1  # a repeated Idempotency-Key is not a second acceptance
    events = AuditEvent.objects.filter(object_id=str(instance.pk))
    trail = json.dumps(list(events.values_list("before", "after", "metadata")))
    assert "CARD-9021" not in trail and "TAXPAYER-4411" not in trail


def test_two_waiting_instances_make_a_message_ambiguous(actors, process):
    owner = actors[0]
    deploy(actors, process, chain(("startEvent", "SE-0611"), catch("IC-0612"), ("endEvent", "EE-0613")))
    begin(owner, process, business_key="SAME")
    begin(owner, process, business_key="SAME")
    assert refusal(process, "paid", "SAME") == "ambiguous"


def test_a_correlation_key_is_the_expression_as_text_and_a_null_one_is_an_incident(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0621"), catch("IC-0622", govtic__correlation="order"), ("endEvent", "EE-0623")
        ),
    )
    flagged = begin(owner, process, business_key="CASE-1", variables={"order": True})
    assert flagged.subscriptions.get().correlation == "true"
    unset = begin(owner, process, business_key="CASE-2", variables={})  # no key any sender could use
    incident = unset.incidents.get()
    assert (incident.kind, incident.element_id, incident.message) == (
        "EXPRESSION",
        "IC-0622",
        "The correlation key is empty.",
    )
    assert not unset.subscriptions.exists()


def test_a_message_start_starts_an_instance_with_the_correlation_as_business_key(actors, process):
    deploy(
        actors,
        process,
        chain(element("startEvent", "SE-0621", message("SE-0621")), ("endEvent", "EE-0622")),
    )
    result = deliver(process, "paid", "ORDER-7", {"amount": 3})
    instance = m.ProcessInstance.objects.get(pk=result["instance"])
    assert result["started"] is True
    assert (instance.business_key, instance.variables, instance.state, instance.started_by) == (
        "ORDER-7",
        {"amount": 3},
        "COMPLETED",
        None,
    )
    assert refusal(process, "shipped", "ORDER-7") == "missing"
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    assert refusal(process, "paid", "ORDER-8") == "blocked"


def test_message_boundaries_interrupt_their_task_or_run_beside_it(actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        chain(
            ("startEvent", "SE-0631"),
            ("userTask", "UT-0632", {"govtic__performer": "owner"}),
            ("endEvent", "EE-0633"),
        ),
        element("boundaryEvent", "BE-0634", message("BE-0634"), attachedToRef="UT-0632"),
        element(
            "boundaryEvent",
            "BE-0635",
            message("BE-0635", "MSG-0002"),
            attachedToRef="UT-0632",
            cancelActivity="false",
        ),
        element("endEvent", "EE-0636"),
        element("task", "T-0637"),
        flow("SF-0638", "BE-0634", "EE-0636"),
        flow("SF-0639", "BE-0635", "T-0637"),
    )
    instance = begin(owner, process, business_key="K")
    deliver(process, "shipped", "K", {"n": 1})
    deliver(process, "shipped", "K", {"n": 2})
    instance.refresh_from_db()
    assert instance.tokens.filter(element_id="T-0637", state="DONE").count() == 2
    assert states(instance)["UT-0632"] == "WAITING" and instance.variables == {"n": 2}
    task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="UT-0632").pk))
    deliver(process, "paid", "K")
    task.refresh_from_db()
    instance.refresh_from_db()
    assert task.status == "CANCELLED"
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0636")
    assert states(instance)["UT-0632"] == "CANCELLED"
    assert refusal(process, "shipped", "K") == "missing"


GATEWAY = (
    element("startEvent", "SE-0641"),
    element("eventBasedGateway", "GE-0642"),
    catch("IC-0643"),
    element("intermediateCatchEvent", "IC-0644", timer("IC-0644", "duration", "PT1H")),
    element("endEvent", "EE-0645"),
    element("endEvent", "EE-0646"),
    flow("SF-0647", "SE-0641", "GE-0642"),
    flow("SF-0648", "GE-0642", "IC-0643"),
    flow("SF-0649", "GE-0642", "IC-0644"),
    flow("SF-0650", "IC-0643", "EE-0645"),
    flow("SF-0651", "IC-0644", "EE-0646"),
)


def test_an_event_based_gateway_takes_the_message_that_comes_before_its_timer(actors, process, clock):
    owner = actors[0]
    deploy(actors, process, *GATEWAY)
    instance = begin(owner, process, business_key="G")
    gate = instance.tokens.get(element_id="GE-0642")
    assert (gate.state, gate.wait) == ("WAITING", "EVENT")
    assert {s.element_id: s.token_id for s in instance.subscriptions.all()} == {
        "IC-0643": gate.pk,
        "IC-0644": gate.pk,
    }
    deliver(process, "paid", "G", {"paid": True})
    instance.refresh_from_db()
    assert (instance.state, instance.end_element, instance.variables) == (
        "COMPLETED",
        "EE-0645",
        {"paid": True},
    )
    assert states(instance) == {"SE-0641": "DONE", "GE-0642": "DONE", "IC-0643": "DONE", "EE-0645": "DONE"}
    assert instance.tokens.get(element_id="IC-0643").via_flow == "SF-0648"
    assert not instance.subscriptions.filter(active=True).exists()
    clock.tick(hours=2)  # the losing timer's job is a no-op
    assert "IC-0644" not in states(instance)


def test_an_event_based_gateway_takes_its_timer_when_no_message_came(actors, process, clock):
    owner = actors[0]
    deploy(actors, process, *GATEWAY)
    instance = begin(owner, process, business_key="G")
    clock.tick(hours=1)
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0646")
    assert not instance.subscriptions.filter(active=True).exists()
    assert refusal(process, "paid", "G") == "missing"


@pytest.fixture
def target(actors, process):
    return another(process, "TGT")


def sender(actors, process, *, target_code="TGT", correlation=None, **extra):
    """A send task whose payload is its parameters: ``amount`` computed, and any ``extra`` values."""
    entries = "".join(
        f"<govtic:param name={quoteattr(name)} value={quoteattr(text)} />"
        for name, text in {"amount": "=amount * 2", **extra}.items()
    )
    send = element(
        "sendTask",
        "SD-0662",
        f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>",
        messageRef="MSG-0001",
        **({"govtic__targetProcess": target_code} if target_code else {}),
        **({"govtic__correlation": correlation} if correlation else {}),
    )
    return deploy(actors, process, chain(("startEvent", "SE-0661"), send, ("endEvent", "EE-0663")))


def test_a_send_task_delivers_to_another_process_receive_task(actors, process, target):
    owner = actors[0]
    deploy(
        actors,
        target,
        chain(
            ("startEvent", "SE-0671"),
            element("receiveTask", "RC-0672", messageRef="MSG-0001", govtic__correlation="ref"),
            ("endEvent", "EE-0673"),
        ),
    )
    waiting = begin(owner, target, variables={"ref": "R-9"})
    sender(actors, process, correlation="ref", label="Order {ref}", echo="{amount}")
    sent = begin(owner, process, variables={"amount": 5, "ref": "R-9"})
    assert (sent.state, sent.tokens.get(element_id="SD-0662").state) == ("COMPLETED", "DONE")
    waiting.refresh_from_db()
    # the payload is the send's parameters: computed, filled in from the case, and a number kept as one
    assert (waiting.state, waiting.variables) == (
        "COMPLETED",
        {"ref": "R-9", "amount": 10, "label": "Order R-9", "echo": 5},
    )
    assert BackgroundJob.objects.get(unique_key=f"bpms-send:{sent.tokens.get(element_id='SD-0662').pk}")
    accepted = AuditEvent.objects.get(action="WORKFLOW_BPMS_MESSAGE_ACCEPTED")  # a send is the system's
    assert (accepted.object_id, accepted.actor, accepted.metadata) == (
        str(waiting.pk),
        None,
        {"message": "paid"},
    )


def test_a_send_starts_another_process_at_its_message_start_and_a_refusal_is_an_incident(
    actors, process, target
):
    owner = actors[0]
    deploy(
        actors, target, chain(element("startEvent", "SE-0681", message("SE-0681")), ("endEvent", "EE-0682"))
    )
    sender(actors, process)
    begin(owner, process, business_key="B-1", variables={"amount": 2})
    started = target.instances.get()
    assert (started.business_key, started.variables, started.state) == ("B-1", {"amount": 4}, "COMPLETED")

    m.ITProcess.objects.filter(pk=target.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    refused = begin(owner, process, business_key="B-2", variables={"amount": 2})
    assert refused.state == "COMPLETED"  # the sender did not wait for the delivery
    incident = refused.incidents.get()
    assert (incident.kind, incident.element_id, incident.state) == ("SERVICE", "SD-0662", "OPEN")
    assert "starts no new instances" in incident.message
    assert target.instances.count() == 1


def test_a_send_without_a_target_is_only_recorded(actors, process):
    owner = actors[0]
    sender(actors, process, target_code=None)
    instance = begin(owner, process)
    token = instance.tokens.get(element_id="SD-0662")
    assert instance.state == "COMPLETED"
    assert (token.state, token.note) == ("DONE", "Recorded, delivered outside the platform.")
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-send:").exists()


MESSAGE_START = chain(element("startEvent", "SE-0691", message("SE-0691")), ("endEvent", "EE-0692"))


def post(client, process, idempotency_key=None, **body):
    headers = {"HTTP_IDEMPOTENCY_KEY": idempotency_key} if idempotency_key else {}
    return client.post(
        f"/api/v1/portfolio/processes/{process.pk}/messages/",
        body,
        content_type="application/json",
        **headers,
    )


def test_the_messages_api_is_idempotent_and_answers_404_409_and_403(client, actors, process, user_factory):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    first = post(client, process, "abc", name="paid", correlation_key="K-1", payload={"x": 1})
    assert first.status_code == 202, first.content
    assert first.json()["started"] is True
    again = post(client, process, "abc", name="paid", correlation_key="K-1", payload={"x": 1})
    assert (again.status_code, again.json()) == (202, first.json())
    assert process.instances.count() == 1
    instance = process.instances.get()
    assert (instance.business_key, instance.started_by) == ("K-1", actors[0])
    assert post(client, process, name="shipped", correlation_key="K-1").status_code == 404
    assert post(client, process, name="paid", correlation_key="K-1", payload=["x"]).status_code == 400
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    blocked = post(client, process, name="paid", correlation_key="K-2")
    assert blocked.status_code == 409 and "starts no new instances" in str(blocked.json())
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert post(client, process, name="paid", correlation_key="K-3").status_code == 403


@pytest.mark.parametrize(
    ("role", "expected"), [(Role.VIEWER, 403), (Role.GOVERNANCE_MANAGER, 202)], ids=["viewer", "manager"]
)
def test_a_service_account_sends_messages_with_its_own_rights(
    client, actors, process, user_factory, role, expected
):
    deploy(actors, process, MESSAGE_START)
    admin = user_factory(role=Role.ADMIN)
    _token, raw = service_token(admin, role=role, allow_write=True)
    # Its owner operates the process, but the account acts on what its own roles allow.
    m.ITProcess.objects.filter(pk=process.pk).update(owner=admin)
    response = client.post(
        f"/api/v1/portfolio/processes/{process.pk}/messages/",
        {"name": "paid", "correlation_key": "S-1"},
        content_type="application/json",
        **bearer(raw),
    )
    assert response.status_code == expected, response.content
    run_jobs()
    assert process.instances.count() == (1 if expected == 202 else 0)  # started, and ran to its end
    assert not process.instances.exclude(state="COMPLETED").exists()


def test_the_process_page_shows_where_a_message_start_is_posted(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    page = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    endpoint = f"<code>POST /api/v1/portfolio/processes/{process.pk}/messages/</code>"
    assert f'Message: paid<span class="block text-sm text-muted">{endpoint}</span>' in page  # a line apart


ONE_TASK_WITH_BOUNDARY = (
    chain(
        ("startEvent", "SE-0701"),
        ("userTask", "UT-0702", {"govtic__performer": "owner"}),
        ("endEvent", "EE-0703"),
    ),
    element("boundaryEvent", "BE-0704", message("BE-0704"), attachedToRef="UT-0702"),
    element("endEvent", "EE-0705"),
    flow("SF-0706", "BE-0704", "EE-0705"),
)


def test_a_task_done_before_its_interrupting_message_stays_done(actors, process):
    owner = actors[0]
    deploy(actors, process, *ONE_TASK_WITH_BOUNDARY)
    instance = begin(owner, process, business_key="L")
    task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="UT-0702").pk))
    work.transition_task(actor=owner, task=task, action="done")  # its job has not run yet
    engine.correlate(None, process, name="paid", key="L", payload={"late": True})
    message_job = BackgroundJob.objects.get(job_type="bpms.signal", payload__kind="message")
    subscription = instance.subscriptions.get()
    assert handlers["bpms.signal"](message_job.payload) == {
        "state": "COMPLETED",
        "dropped": str(subscription.pk),
    }
    instance.refresh_from_db()
    task.refresh_from_db()
    assert (instance.end_element, task.status, instance.variables) == ("EE-0703", "DONE", {})


def test_a_second_message_for_a_consumed_catch_is_dropped(actors, process):
    owner = actors[0]
    deploy(actors, process, chain(("startEvent", "SE-0711"), catch("IC-0712"), ("endEvent", "EE-0713")))
    instance = begin(owner, process, business_key="D")
    engine.correlate(None, process, name="paid", key="D", payload={"n": 1})
    engine.correlate(None, process, name="paid", key="D", payload={"n": 2})
    subscription = instance.subscriptions.get()
    assert run_jobs() == [{"state": "COMPLETED"}, {"state": "COMPLETED", "dropped": str(subscription.pk)}]
    instance.refresh_from_db()
    assert instance.variables == {"n": 1}


def test_an_oversized_message_is_refused_without_an_incident(actors, process):
    owner = actors[0]
    deploy(actors, process, chain(("startEvent", "SE-0721"), catch("IC-0722"), ("endEvent", "EE-0723")))
    instance = begin(owner, process, business_key="O", variables={"blob": "x" * (256 * 1024 - 100)})
    engine.correlate(None, process, name="paid", key="O", payload={"more": "y" * 200})
    assert run_jobs() == [{"state": "RUNNING", "refused": "Process variables are limited to 256 KB."}]
    assert not instance.incidents.exists() and instance.subscriptions.get().active
    deliver(process, "paid", "O", {"ok": 1})
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"


def test_two_waits_in_one_instance_make_a_message_ambiguous(client, actors, process):
    owner = actors[0]
    deploy(
        actors,
        process,
        element("startEvent", "SE-0731"),
        element("parallelGateway", "GP-0732"),
        catch("IC-0733"),
        catch("IC-0734"),
        flow("SF-0735", "SE-0731", "GP-0732"),
        flow("SF-0736", "GP-0732", "IC-0733"),
        flow("SF-0737", "GP-0732", "IC-0734"),
        element("endEvent", "EE-0738"),
        flow("SF-0739", "IC-0733", "EE-0738"),
        flow("SF-0740", "IC-0734", "EE-0738"),
    )
    begin(owner, process, business_key="A")
    client.force_login(owner)
    response = post(client, process, name="paid", correlation_key="A")
    assert response.status_code == 409
    assert "More than one waiting element matches this message" in str(response.json())


def test_test_and_real_messages_stay_apart(client, actors, process, target):
    owner = actors[0]
    deploy(
        actors,
        target,
        chain(
            ("startEvent", "SE-0741"),
            element("receiveTask", "RC-0742", messageRef="MSG-0001"),
            ("endEvent", "EE-0743"),
        ),
    )
    real = begin(owner, target, business_key="K")
    sender(actors, process)
    test_sender = begin(owner, process, business_key="K", variables={"amount": 1}, is_test=True)
    real.refresh_from_db()
    assert real.state == "RUNNING" and real.subscriptions.get().active  # a test send reaches no real instance
    assert test_sender.incidents.get().message == "No process instance is waiting for this message."

    real_sender = begin(owner, process, business_key="K", variables={"amount": 1})
    real.refresh_from_db()
    assert real.state == "COMPLETED" and not real_sender.incidents.exists()

    test_receiver = begin(owner, target, business_key="T", is_test=True)
    client.force_login(owner)
    assert post(client, target, name="paid", correlation_key="T").status_code == 404
    assert post(client, target, name="paid", correlation_key="T", test=True).status_code == 202
    run_jobs()
    test_receiver.refresh_from_db()
    assert test_receiver.state == "COMPLETED"


def test_a_send_job_run_again_delivers_nothing_twice_and_its_refusal_is_only_resolved(
    actors, process, target
):
    owner = actors[0]
    deploy(
        actors, target, chain(element("startEvent", "SE-0751", message("SE-0751")), ("endEvent", "EE-0752"))
    )
    sender(actors, process)
    sent = begin(owner, process, business_key="R-1", variables={"amount": 1})
    job = BackgroundJob.objects.get(unique_key__startswith="bpms-send:")
    first = target.instances.get()
    assert handlers["bpms.signal"](job.payload) == {"instance": str(first.pk), "started": True}
    assert target.instances.count() == 1

    m.ITProcess.objects.filter(pk=target.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    refused = begin(owner, process, business_key="R-2", variables={"amount": 1})
    job = BackgroundJob.objects.get(unique_key=f"bpms-send:{refused.tokens.get(element_id='SD-0662').pk}")
    handlers["bpms.signal"](job.payload)
    incident = refused.incidents.get()  # still one
    with pytest.raises(ValidationError, match="This incident can only be resolved."):
        engine.retry(owner, incident)
    assert sent.state == "COMPLETED"


def test_a_reused_idempotency_key_with_another_message_is_refused(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    assert post(client, process, "k", name="paid", correlation_key="K-1", payload={"x": 1}).status_code == 202
    other = post(client, process, "k", name="paid", correlation_key="K-1", payload={"x": 2})
    assert other.status_code == 422
    assert process.instances.count() == 1


def test_a_send_to_a_process_moved_out_of_the_unit_line_is_refused(actors, process, target, other_unit):
    deploy(
        actors, target, chain(element("startEvent", "SE-0681", message("SE-0681")), ("endEvent", "EE-0682"))
    )
    sender(actors, process)
    m.ITProcess.objects.filter(pk=target.pk).update(unit=other_unit)
    refused = begin(actors[0], process, business_key="B-3", variables={"amount": 2})
    incident = refused.incidents.get()
    assert (incident.kind, incident.element_id) == ("SERVICE", "SD-0662")
    assert "outside the process unit" in incident.message and not target.instances.exists()


def test_a_client_idempotency_key_cannot_take_the_engine_namespace(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    response = post(client, process, f"{engine.INTERNAL_KEY}send:x", name="paid", correlation_key="K-1")
    assert response.status_code == 400 and "Idempotency-Key" in response.json()["error"]["detail"]
    assert not process.instances.exists()


def test_the_starter_task_of_a_service_account_start_goes_to_the_process_owner(
    client, actors, process, user_factory
):
    review = ("userTask", "UT-0693", {"govtic__performer": "starter", "name": "Review"})
    deploy(
        actors,
        process,
        chain(element("startEvent", "SE-0691", message("SE-0691")), review, ("endEvent", "EE-0692")),
    )
    admin = user_factory(role=Role.ADMIN)
    token, raw = service_token(admin, role=Role.GOVERNANCE_MANAGER, allow_write=True)
    m.ITProcess.objects.filter(pk=process.pk).update(owner=admin)
    # The administrator role grants no business work: the owner carries out tasks in the unit through another.
    RoleAssignment.objects.create(user=admin, role_id=Role.GOVERNANCE_MANAGER, unit=process.unit)
    response = client.post(
        f"/api/v1/portfolio/processes/{process.pk}/messages/",
        {"name": "paid", "correlation_key": "S-2"},
        content_type="application/json",
        **bearer(raw),
    )
    assert response.status_code == 202, response.content
    run_jobs()
    assert process.instances.get().started_by == token.user  # the bot started it
    assert Task.objects.get(source_type=engine.SOURCE).assignee == admin


def test_a_chain_of_sends_to_message_starts_stops_after_10_hops(actors, process):
    """A process that messages its own message start: the 11th start in a row is refused."""
    again = element("sendTask", "SD-0702", messageRef="MSG-0001", govtic__targetProcess="BPM")
    deploy(
        actors,
        process,
        chain(element("startEvent", "SE-0701", message("SE-0701")), again, ("endEvent", "EE-0703")),
    )
    engine.correlate(None, process, name="paid", key="K", payload={})
    run_jobs()
    assert sorted(process.instances.values_list("hops", flat=True)) == list(range(11))
    incident = m.ProcessIncident.objects.get()
    assert (incident.instance.hops, incident.kind, incident.element_id) == (10, "SERVICE", "SD-0702")
    assert "more than 10 times in a row" in incident.message


def test_a_send_to_a_process_the_sender_owner_cannot_operate_is_a_service_incident(
    actors, process, target, user_factory
):
    deploy(
        actors, target, chain(element("startEvent", "SE-0681", message("SE-0681")), ("endEvent", "EE-0682"))
    )
    sender(actors, process)
    # The owner changes after the approval: the new one reads and updates processes, but cannot execute them.
    m.ITProcess.objects.filter(pk=process.pk).update(owner=process_editor(user_factory, process.unit))
    refused = begin(actors[0], process, business_key="B-4", variables={"amount": 2})
    incident = refused.incidents.get()
    assert (incident.kind, incident.element_id, incident.state) == ("SERVICE", "SD-0662", "OPEN")
    assert incident.message == "The owner of this process can't operate the process “TGT”."
    assert not target.instances.exists()


def test_each_caller_has_its_own_idempotency_keys(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    first, second = actors
    one = {"name": "paid", "correlation_key": "K-1", "payload": {"x": 1}}
    other = {"name": "paid", "correlation_key": "K-2"}

    def send(user, key, body):
        client.force_login(user)
        return post(client, process, key, **body)

    mine, theirs = send(first, "shared", one), send(second, "shared", one)
    assert (mine.status_code, theirs.status_code) == (202, 202)
    assert mine.json()["instance"] != theirs.json()["instance"]  # not the other caller's result
    # A key another caller used is not seen: it may carry another message here (its own caller is refused).
    assert (send(first, "own", one).status_code, send(second, "own", other).status_code) == (202, 202)
    assert send(second, "own", one).status_code == 422
    assert process.instances.count() == 4
    assert send(first, "shared", one).json() == mine.json()
    assert send(second, "shared", one).json() == theirs.json()
    assert process.instances.count() == 4


def test_a_message_payload_cannot_carry_a_reserved_name(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    for names in (["record"], ["starter", "business_key"]):
        response = post(client, process, name="paid", correlation_key="K-1", payload=dict.fromkeys(names, 1))
        assert response.status_code == 400, response.content
        assert f"reserved by the platform: {', '.join(sorted(names))}." in str(response.json())
    ok = post(client, process, name="paid", correlation_key="K-1", payload={"order": {"record": 1}})
    assert ok.status_code == 202  # only the top level names variables
    assert process.instances.get().variables == {"order": {"record": 1}}
    with pytest.raises(ValidationError, match="reserved by the platform: record"):
        engine.correlate(None, process, name="paid", key="K-2", payload={"record": 1})  # an internal send
