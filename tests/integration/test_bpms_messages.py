import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import BackgroundJob, Role
from governance import models as m
from governance.services import bpms_engine as engine
from tests.integration.test_bpms_timers import clock as _fixture_clock
from tests.integration.test_bpms_timers import timer
from tests.support.access_tokens import bearer, service_token
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, run_jobs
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


def test_two_waiting_instances_make_a_message_ambiguous(actors, process):
    owner = actors[0]
    deploy(actors, process, chain(("startEvent", "SE-0611"), catch("IC-0612"), ("endEvent", "EE-0613")))
    begin(owner, process, business_key="SAME")
    begin(owner, process, business_key="SAME")
    assert refusal(process, "paid", "SAME") == "ambiguous"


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


def sender(actors, process, *, target_code="TGT", correlation=None):
    send = element(
        "sendTask",
        "SD-0662",
        '<bpmn:extensionElements><govtic:param name="amount" value="amount * 2" /></bpmn:extensionElements>',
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
    sender(actors, process, correlation="ref")
    sent = begin(owner, process, variables={"amount": 5, "ref": "R-9"})
    assert (sent.state, sent.tokens.get(element_id="SD-0662").state) == ("COMPLETED", "DONE")
    waiting.refresh_from_db()
    assert (waiting.state, waiting.variables) == ("COMPLETED", {"ref": "R-9", "amount": 10})
    assert BackgroundJob.objects.get(unique_key=f"bpms-send:{sent.tokens.get(element_id='SD-0662').pk}")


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


def test_a_service_token_sends_messages_with_its_owner_rights(client, actors, process, user_factory):
    deploy(actors, process, MESSAGE_START)
    admin = user_factory(role=Role.ADMIN)
    _token, raw = service_token(admin, role=Role.VIEWER, allow_write=True)
    m.ITProcess.objects.filter(pk=process.pk).update(owner=admin)  # the token's owner may start it
    response = client.post(
        f"/api/v1/portfolio/processes/{process.pk}/messages/",
        {"name": "paid", "correlation_key": "S-1"},
        content_type="application/json",
        **bearer(raw),
    )
    assert response.status_code == 202, response.content
    run_jobs()
    assert process.instances.get().state == "COMPLETED"


def test_the_process_page_shows_where_a_message_start_is_posted(client, actors, process):
    deploy(actors, process, MESSAGE_START)
    client.force_login(actors[0])
    page = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert f"paid (<code>POST /api/v1/portfolio/processes/{process.pk}/messages/</code>)" in page
