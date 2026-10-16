import pytest
from django.utils import timezone

from core.models import Role
from governance import models as m
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, run_jobs
from work.models import Task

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


def test_start_with_variables_lists_and_retrieves_the_instance(client, actors, process, live):
    client.force_login(actors[0])
    response = start(client, process, business_key="API-1", variables={"amount": 3}, test=True)
    assert response.status_code == 201, response.content
    data = response.json()
    assert (data["business_key"], data["variables"], data["is_test"], data["state"]) == (
        "API-1",
        {"amount": 3},
        True,
        "RUNNING",
    )
    assert data["version"] == live.revision.semver and data["process"] == str(process.pk)
    run_jobs()
    item = client.get(f"{INSTANCES}{data['id']}/").json()
    assert item["current_elements"] == ["Review"] and item["open_incidents"] == 0
    listed = client.get(f"/api/v1/portfolio/processes/{process.pk}/instances/").json()
    assert [row["id"] for row in listed["results"]] == [data["id"]]


def test_start_refusals(client, actors, process, live, user_factory):
    client.force_login(actors[0])
    assert start(client, process, variables={"blob": "x" * 300_000}).status_code == 400
    assert start(client, process, variables=["not", "an", "object"]).status_code == 400
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    response = start(client, process)
    assert response.status_code == 409
    assert "starts no new instances" in str(response.json())
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.ACTIVE)
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert start(client, process).status_code == 403
    assert not m.ProcessInstance.objects.exists()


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

    cancel = f"{INSTANCES}{first}/cancel/"
    assert client.post(cancel, {}, content_type="application/json").status_code == 400
    response = client.post(cancel, {"reason": "Duplicate"}, content_type="application/json")
    assert response.status_code == 200 and response.json()["state"] == "TERMINATED"
    assert client.post(cancel, {"reason": "Again"}, content_type="application/json").status_code == 400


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
    body = {"reason": "No", "note": "No"}
    for url in (
        f"{INSTANCES}{instance}/cancel/",
        f"{INCIDENTS}{incident.pk}/retry/",
        f"{INCIDENTS}{incident.pk}/resolve/",
    ):
        assert client.post(url, body, content_type="application/json").status_code == 404, url
    incident.refresh_from_db()
    assert incident.state == "OPEN"
