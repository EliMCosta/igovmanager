import pytest
from django.utils import timezone

from core.models import AuditEvent, Role
from governance import models as m
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, process_editor, run_jobs
from work.models import Task, TaskFieldDefinition, TaskTemplate

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

XML = definitions(
    chain(
        ("startEvent", "SE-0701"),
        ("userTask", "UT-0702", {"govtic__performer": "owner", "name": "Review"}),
        ("endEvent", "EE-0703"),
    )
)
INSTANCES = "/api/v1/portfolio/processes/instances/"
INCIDENTS = "/api/v1/portfolio/processes/incidents/"


@pytest.fixture
def live(actors, process):
    return adopt(actors, process, XML)


def start(client, process, **payload):
    return client.post(
        f"/api/v1/portfolio/processes/{process.pk}/instances/", payload, content_type="application/json"
    )


def test_start_with_variables_lists_and_retrieves_the_instance(client, actors, process, live, user_factory):
    client.force_login(actors[0])
    response = start(client, process, business_key="API-1", variables={"amount": 3}, test=True)
    assert response.status_code == 201, response.content
    data = response.json()
    assert (data["business_key"], data["is_test"], data["state"]) == ("API-1", True, "RUNNING")
    assert "variables" not in data  # only an instance's own page carries them
    assert data["version"] == live.revision.semver and data["process"] == str(process.pk)
    run_jobs()
    item = client.get(f"{INSTANCES}{data['id']}/").json()
    assert item["current_elements"] == ["Review"] and item["open_incidents"] == 0
    assert item["variables"] == {"amount": 3}
    listed = client.get(f"/api/v1/portfolio/processes/{process.pk}/instances/").json()
    assert [row["id"] for row in listed["results"]] == [data["id"]]
    rows = listed["results"] + client.get(INSTANCES).json()["results"]
    assert len(rows) == 2 and all("variables" not in row for row in rows)

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))  # reads the instance, not its data
    seen = client.get(f"{INSTANCES}{data['id']}/").json()
    assert (seen["business_key"], seen["state"], seen["variables"]) == ("API-1", "RUNNING", None)


def test_start_refusals(client, actors, process, live, user_factory):
    client.force_login(actors[0])
    assert start(client, process, variables={"blob": "x" * 300_000}).status_code == 400
    assert start(client, process, variables=["not", "an", "object"]).status_code == 400
    reserved = start(client, process, variables={"amount": 1, "starter": 7, "record": {}})
    assert reserved.status_code == 400
    assert "reserved by the platform: record, starter." in str(reserved.json())
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    response = start(client, process)
    assert response.status_code == 409
    assert "starts no new instances" in str(response.json())
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.ACTIVE)
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert start(client, process).status_code == 403
    assert not m.ProcessInstance.objects.exists()


def test_a_start_with_a_form_takes_only_its_fields_typed_and_its_required_ones(client, actors, process):
    template = TaskTemplate.objects.create(name="Request")
    TaskFieldDefinition.objects.create(
        template=template, key="amount", label="Amount", field_type="NUMBER", required=True
    )
    adopt(actors, process, XML.replace('id="SE-0701"', f'id="SE-0701" govtic:template="{template.pk}"'))
    client.force_login(actors[0])
    missing = start(client, process, variables={})
    assert missing.status_code == 400 and "Amount is required." in str(missing.json())
    unknown = start(client, process, variables={"amount": 3, "colour": "red"})
    assert unknown.status_code == 400 and "Unknown custom fields: colour." in str(unknown.json())
    assert not m.ProcessInstance.objects.exists()
    assert start(client, process, variables={"amount": "12.50"}).status_code == 201
    assert m.ProcessInstance.objects.get().variables == {"amount": 12.5}


def test_lists_are_scoped_and_filtered(client, actors, process, live, user_factory, other_unit):
    client.force_login(actors[0])
    real = start(client, process, business_key="REAL").json()
    test = start(client, process, business_key="TEST", test=True).json()

    def ids(**query):
        return {row["id"] for row in client.get(INSTANCES, query).json()["results"]}

    assert ids() == {real["id"], test["id"]}
    assert ids(process=str(process.pk), is_test="true") == {test["id"]}
    assert ids(state="COMPLETED") == set()
    assert client.get(INSTANCES, {"state": "BOGUS"}).status_code == 400

    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    assert ids() == set()
    assert client.get(f"{INSTANCES}{real['id']}/").status_code == 404


def test_cancel_and_incident_retry_and_resolve(client, actors, process, live, user_factory):
    client.force_login(actors[0])
    first, second = (start(client, process).json()["id"] for _ in range(2))
    run_jobs()
    for pk in (first, second):
        task = Task.objects.get(
            source_object_id=str(m.ProcessToken.objects.get(instance_id=pk, element_id="UT-0702").pk)
        )
        task.status, task.closed_at = "CANCELLED", timezone.now()
        task.save()
    run_jobs()
    incidents = {row["instance"]: row for row in client.get(INCIDENTS, {"state": "OPEN"}).json()["results"]}
    assert incidents.keys() == {first, second}
    assert incidents[first]["kind"] == "TASK_CANCELLED" and incidents[first]["element"] == "Review"
    assert incidents[first]["retryable"] is True  # its token waits, as the instance page offers Retry
    assert client.get(f"{INSTANCES}{first}/").json()["open_incidents"] == 1

    viewer = user_factory(role=Role.VIEWER, unit=process.unit)
    client.force_login(viewer)
    assert client.post(f"{INCIDENTS}{incidents[first]['id']}/retry/").status_code == 403
    client.force_login(actors[0])
    retried = client.post(f"{INCIDENTS}{incidents[first]['id']}/retry/")
    assert retried.status_code == 200 and retried.json()["state"] == "RESOLVED"
    assert retried.json()["retryable"] is False
    run_jobs()
    resolve = f"{INCIDENTS}{incidents[second]['id']}/resolve/"
    assert client.post(resolve, {}, content_type="application/json").status_code == 400
    resolved = client.post(resolve, {"note": "Settled"}, content_type="application/json")
    assert resolved.status_code == 200 and resolved.json()["details"]["note"] == "Settled"
    assert client.post(resolve, {"note": "Again"}, content_type="application/json").status_code == 400
    assert client.get(f"{INCIDENTS}{incidents[second]['id']}/").json()["details"] == {"note": "Settled"}

    client.force_login(viewer)  # sees the incident, not its details
    seen = client.get(f"{INCIDENTS}{incidents[second]['id']}/").json()
    assert (seen["kind"], seen["state"], seen["details"]) == ("TASK_CANCELLED", "RESOLVED", {})
    rows = client.get(INCIDENTS).json()["results"]
    assert len(rows) == 2 and all(row["details"] == {} for row in rows)
    client.force_login(actors[0])

    cancel = f"{INSTANCES}{first}/cancel/"
    assert client.post(cancel, {}, content_type="application/json").status_code == 400
    response = client.post(cancel, {"reason": "Duplicate"}, content_type="application/json")
    assert response.status_code == 200 and response.json()["state"] == "TERMINATED"
    assert client.post(cancel, {"reason": "Again"}, content_type="application/json").status_code == 400


def test_an_operator_corrects_a_variable_of_an_instance_an_open_incident_holds(
    client, actors, process, live, user_factory
):
    client.force_login(actors[0])
    pk = start(client, process, variables={"amount": 3}).json()["id"]
    run_jobs()
    url = f"{INSTANCES}{pk}/correct/"
    body = {"name": "amount", "value": "=amount * 4", "reason": "Typed wrong in the request"}

    def correct(**changes):
        return client.post(url, {**body, **changes}, content_type="application/json")

    assert correct().status_code == 400  # no incident holds the instance yet: nothing to retry
    token = m.ProcessToken.objects.get(instance_id=pk, element_id="UT-0702")
    task = Task.objects.get(source_object_id=str(token.pk))
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert correct().status_code == 403
    client.force_login(actors[0])
    assert correct(name="record").status_code == 400  # reserved by the platform
    assert correct(reason=" ").status_code == 400
    no_value = client.post(url, {"name": "amount", "reason": "No value"}, content_type="application/json")
    assert no_value.status_code == 400
    assert client.get(f"{INSTANCES}{pk}/").json()["variables"] == {"amount": 3}

    response = correct()
    assert response.status_code == 200 and response.json()["id"] == pk
    assert client.get(f"{INSTANCES}{pk}/").json()["variables"] == {"amount": 12}
    event = AuditEvent.objects.get(action="WORKFLOW_BPMS_VARIABLE_CORRECTED")
    assert (event.actor, event.metadata) == (
        actors[0],
        {"variable": "amount", "reason": "Typed wrong in the request"},
    )


def test_a_start_event_is_chosen_when_several_take_no_trigger(client, actors, process):
    adopt(
        actors,
        process,
        definitions(
            element("startEvent", "SE-0711")
            + element("startEvent", "SE-0712")
            + element("endEvent", "EE-0713")
            + flow("SF-0714", "SE-0711", "EE-0713")
            + flow("SF-0715", "SE-0712", "EE-0713")
        ),
    )
    client.force_login(actors[0])
    assert start(client, process).status_code == 400
    response = start(client, process, element="SE-0712")
    assert response.status_code == 201, response.content
    assert m.ProcessToken.objects.get(instance_id=response.json()["id"]).element_id == "SE-0712"


def test_another_unit_cannot_reach_instances_or_incidents(
    client, actors, process, live, user_factory, other_unit
):
    client.force_login(actors[0])
    instance = start(client, process).json()["id"]
    run_jobs()
    token = m.ProcessToken.objects.get(instance_id=instance, element_id="UT-0702")
    task = Task.objects.get(source_object_id=str(token.pk))
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    incident = m.ProcessIncident.objects.get()
    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    body = {"reason": "No", "note": "No", "name": "amount", "value": "1"}
    for url in (
        f"{INSTANCES}{instance}/cancel/",
        f"{INSTANCES}{instance}/correct/",
        f"{INCIDENTS}{incident.pk}/retry/",
        f"{INCIDENTS}{incident.pk}/resolve/",
    ):
        assert client.post(url, body, content_type="application/json").status_code == 404, url
    incident.refresh_from_db()
    assert incident.state == "OPEN"


def test_the_owner_and_unit_of_an_executable_process_change_only_through_its_operators(
    client, actors, process, live, user_factory, other_unit
):
    owner, manager = actors
    unit = process.unit
    editor = process_editor(user_factory, unit, other_unit)  # reads and updates, cannot execute
    documentary = another(process, "DOC")  # never deployed

    def patch(user, target, **changes):
        client.force_login(user)
        return client.patch(
            f"/api/v1/portfolio/processes/{target.pk}/", changes, content_type="application/json"
        )

    for changes in ({"owner": editor.pk}, {"unit": str(other_unit.pk)}):
        assert patch(editor, process, **changes).status_code == 403, changes
    process.refresh_from_db()
    assert (process.owner, process.unit) == (owner, unit)
    # Values that stay the same are no change: a full update by the editor goes through.
    same = patch(editor, process, name="Renamed", owner=owner.pk, unit=str(unit.pk))
    assert same.status_code == 200, same.content

    changed = patch(editor, documentary, owner=editor.pk, unit=str(other_unit.pk))
    documentary.refresh_from_db()
    assert changed.status_code == 200 and (documentary.owner, documentary.unit) == (editor, other_unit)

    assert patch(manager, process, owner=manager.pk).status_code == 200  # executes processes in the unit
    m.ITProcess.objects.filter(pk=process.pk).update(owner=editor)
    assert patch(editor, process, unit=str(other_unit.pk)).status_code == 200  # the owner operates it
    process.refresh_from_db()
    assert (process.owner, process.unit) == (editor, other_unit)
