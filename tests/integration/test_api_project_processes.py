"""The API of a project's processes: list, start, cancel and change who performs, as the project page does."""

import json
import uuid
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.models import ModuleConfiguration
from governance.bpms_models import ProcessInstance
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.project_processes import begin
from tests.support.project_processes import world as _fixture_world

actors = _fixture_actors
process = _fixture_process
world = _fixture_world

pytestmark = pytest.mark.django_db


def url(w, *rest):
    return "/".join([f"/api/v1/portfolio/projects/{w.project.pk}/processes", *rest, ""])


def payload(w, **extra):
    return {
        "process": str(w.process.pk),
        "reference": "Product X",
        "delivery": str(w.delivery.pk),
        "responsibilities": {"executor": f"user:{w.member.pk}"},
        "variables": {"amount": 3},
        "start_key": "form-1",
        **extra,
    }


def test_the_manager_starts_a_process_once_per_start_key(client, world):
    w = world
    client.force_login(w.manager)
    first = client.post(url(w), payload(w), content_type="application/json")
    assert first.status_code == 201, first.content
    data = first.json()
    instance = ProcessInstance.objects.get(pk=data["id"])
    assert (instance.project, instance.project_parent, instance.business_key) == (
        w.project,
        w.delivery,
        "Product X",
    )
    assert data["reference"] == "Product X" and data["process_code"] == w.process.code
    assert data["variables"] == {"amount": 3}  # the manager reads the data
    again = client.post(url(w), payload(w), content_type="application/json")
    assert again.status_code == 200 and again.json()["id"] == data["id"]
    assert ProcessInstance.objects.filter(project=w.project).count() == 1


def test_a_start_is_refused_with_its_reason(client, world):
    w = world
    client.force_login(w.member)  # on the team, not its manager
    assert client.post(url(w), payload(w), content_type="application/json").status_code == 403
    client.force_login(w.manager)
    blank = client.post(url(w), payload(w, reference=" "), content_type="application/json")
    assert blank.status_code == 400
    assert "Give the reference that tells this run apart." in json.dumps(blank.json())
    typed = client.post(url(w), payload(w, responsibilities=["x"]), content_type="application/json")
    assert typed.status_code == 400 and "responsibilities" in typed.json()["error"]["detail"]
    assert not ProcessInstance.objects.exists()


def test_the_team_lists_the_instances_and_only_the_manager_reads_their_data(client, world, user_factory):
    w = world
    instance = begin(w, variables={"amount": 3})
    client.force_login(w.manager)
    [row] = client.get(url(w)).json()
    assert row["id"] == str(instance.pk) and row["variables"] == {"amount": 3}
    assert row["state"] == "RUNNING" and row["current_elements"] == ["Prepare"] and row["open_tasks"] == 1
    client.force_login(w.member)
    [row] = client.get(url(w)).json()
    assert row["variables"] is None and row["responsibilities"] == {"executor": f"user:{w.member.pk}"}
    client.force_login(user_factory(role=None))  # does not see the project
    assert client.get(url(w)).status_code == 404


def test_the_list_reads_in_the_same_queries_however_many_instances(client, world):
    w = world
    begin(w, variables={"amount": 1})
    client.force_login(w.manager)

    def queries():
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url(w))
        assert all(row["variables"] is not None for row in response.json())
        return len(captured)

    one = queries()
    for reference in ("Product Y", "Product Z"):
        begin(w, business_key=reference, variables={"amount": 2})
    assert queries() == one


def test_the_manager_cancels_an_instance_with_a_reason(client, world):
    w = world
    instance = begin(w)
    client.force_login(w.member)
    assert client.post(url(w, str(instance.pk), "cancel"), {"reason": "No longer needed"}).status_code == 403
    client.force_login(w.manager)
    blank = client.post(url(w, str(instance.pk), "cancel"), {"reason": ""})
    assert blank.status_code == 400 and "reason" in blank.json()["error"]["detail"]
    assert client.post(url(w, str(uuid.uuid4()), "cancel"), {"reason": "x"}).status_code == 404
    assert client.post(url(w, "0-0", "cancel"), {"reason": "x"}).status_code == 404  # not an id
    done = client.post(url(w, str(instance.pk), "cancel"), {"reason": "No longer needed"})
    assert done.status_code == 200 and done.json()["state"] == "TERMINATED"


def test_the_manager_changes_who_performs_a_responsibility(client, world):
    w = world
    instance = begin(w)
    holder = {"key": "executor", "value": f"user:{w.operator.pk}"}
    client.force_login(w.member)
    assert client.post(url(w, str(instance.pk), "responsibilities"), holder).status_code == 403
    client.force_login(w.manager)
    unknown = client.post(url(w, str(instance.pk), "responsibilities"), {**holder, "key": "auditor"})
    assert unknown.status_code == 400
    changed = client.post(url(w, str(instance.pk), "responsibilities"), holder)
    assert changed.status_code == 200, changed.content
    assert changed.json()["responsibilities"]["executor"] == f"user:{w.operator.pk}"


def test_the_schema_describes_the_project_process_endpoints():
    output = StringIO()
    call_command("spectacular", format="openapi-json", validate=True, fail_on_warn=True, stdout=output)
    paths = json.loads(output.getvalue())["paths"]
    base = "/api/v1/portfolio/projects/{id}/processes/"
    assert {"get", "post"} <= set(paths[base])
    for action in ("cancel", "responsibilities"):
        assert "post" in paths[f"{base}{{instance_pk}}/{action}/"]


def test_no_process_starts_over_the_api_while_the_processes_module_is_off(client, world):
    """The project's process actions close with the processes module, as its pages do (G04)."""
    w = world
    client.force_login(w.manager)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    assert client.post(url(w), payload(w), content_type="application/json").status_code == 403
    assert client.get(url(w)).status_code == 403
    assert not ProcessInstance.objects.filter(project=w.project).exists()
