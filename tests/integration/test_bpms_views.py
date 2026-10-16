import json

import pytest
from django.forms.models import model_to_dict
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, Role
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions
from tests.support.bpms import adopt, implement, process_editor, run_jobs
from work.models import Task

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

REVIEW = ("userTask", "UT-0602", {"govtic__performer": "owner", "name": "Review"})


def flow_of(*middle):
    return definitions(chain(("startEvent", "SE-0601"), *middle, ("endEvent", "EE-0699")))


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def detail(client, process):
    return client.get(reverse("management:process-detail", args=[process.pk])).content.decode()


@pytest.mark.parametrize(
    ("middle", "mode"),
    [
        (None, "Executed outside the platform"),
        ((REVIEW,), "Executed by the platform"),
        ((REVIEW, ("task", "T-0603")), "Partially executed by the platform"),
        ((("manualTask", "MT-0603", {"govtic__performer": "owner"}),), "Partially executed by the platform"),
        ((("sendTask", "SD-0603"),), "Partially executed by the platform"),
    ],
)
def test_the_execution_section_names_the_mode(client, actors, process, middle, mode):
    if middle:
        adopt(actors, process, flow_of(*middle))
    client.force_login(actors[0])
    page = detail(client, process)
    assert 'id="execution"' in page and mode in page
    assert (reverse("management:process-instance-start", args=[process.pk]) in page) == bool(middle)


def test_the_start_form_follows_permission_and_blockers(client, actors, process, user_factory):
    owner = actors[0]
    deployment = adopt(actors, process, flow_of(REVIEW))
    start_url = reverse("management:process-instance-start", args=[process.pk])
    viewer = user_factory(role=Role.VIEWER, unit=process.unit)
    client.force_login(viewer)
    page = detail(client, process)
    assert start_url not in page and deployment.revision.semver in page
    assert "Started by a person" in page  # the start trigger in words

    client.force_login(owner)
    page = detail(client, process)
    assert start_url in page and 'name="test"' in page
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    page = detail(client, process)
    assert "A suspended or retiring process starts no new instances." in page
    assert f'action="{start_url}"' not in page

    assert client.post(start_url).status_code == 302
    assert not m.ProcessInstance.objects.exists()
    client.force_login(viewer)
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.ACTIVE)
    refused = client.post(start_url, follow=True).content.decode()
    assert "Only the process owner or its managers" in refused and not m.ProcessInstance.objects.exists()


def test_starting_opens_the_instance_page_with_tokens_variables_and_diagram(client, actors, process):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    client.force_login(owner)
    response = client.post(
        reverse("management:process-instance-start", args=[process.pk]), {"business_key": "CASE-7"}
    )
    instance = m.ProcessInstance.objects.get()
    assert response.url.startswith(reverse("management:process-instance-detail", args=[instance.pk]))
    assert (instance.business_key, instance.is_test, instance.started_by) == ("CASE-7", False, owner)
    run_jobs()
    m.ProcessInstance.objects.filter(pk=instance.pk).update(variables={"amount": 12, "note": "x" * 300})
    task = Task.objects.get(source_type="governance.processtoken")
    assert task.source_url == reverse("management:process-instance-detail", args=[instance.pk])

    page = client.get(response.url).content.decode()  # the task links back here
    assert "CASE-7" in page and "Review" in page and "BPM.UT-0602" in page
    assert reverse("management:task-detail", args=[task.pk]) in page
    assert "amount" in page and "12" in page and "x" * 300 not in page  # values are truncated
    config = json.loads(page.split('id="bpm-config" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert config["overlays"] == {"UT-0602": 1} and config["done"] == ["SE-0601"]
    assert config["xml"].startswith("<?xml") and config["editable"] is False

    process_page = detail(client, process)
    assert "CASE-7" in process_page and "Review" in process_page  # latest instances, current elements
    listing = client.get(reverse("management:process-instance-list")).content.decode()
    assert "CASE-7" in listing


def test_a_test_run_starts_on_the_live_version_without_a_pilot(client, actors, process):
    adopt(actors, process, flow_of(REVIEW))
    client.force_login(actors[0])
    client.post(reverse("management:process-instance-start", args=[process.pk]), {"test": "on"})
    assert m.ProcessInstance.objects.get().is_test


def test_incidents_are_retried_and_resolved_and_instances_cancelled(client, actors, process, user_factory):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    first, second = begin(owner, process), begin(owner, process)
    for instance in (first, second):
        task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="UT-0602").pk))
        task.status, task.closed_at = "CANCELLED", timezone.now()
        task.save()
    run_jobs()
    client.force_login(owner)
    page = client.get(reverse("management:process-instance-detail", args=[first.pk])).content.decode()
    incident = first.incidents.get()
    assert (
        "Task cancelled" in page and reverse("management:process-incident-retry", args=[incident.pk]) in page
    )

    client.post(reverse("management:process-incident-retry", args=[incident.pk]))
    run_jobs()
    incident.refresh_from_db()
    assert incident.state == "RESOLVED" and first.tokens.filter(state="WAITING", wait="TASK").exists()
    retried = AuditEvent.objects.get(action="WORKFLOW_BPMS_INCIDENT_RETRIED")
    assert (retried.object_type, retried.object_id, retried.actor) == (
        "governance.processincident",
        str(incident.pk),
        owner,
    )

    other = second.incidents.get()
    client.post(reverse("management:process-incident-resolve", args=[other.pk]), {"note": ""})
    other.refresh_from_db()
    assert other.state == "OPEN"  # a note is required
    client.post(reverse("management:process-incident-resolve", args=[other.pk]), {"note": "Done by phone"})
    run_jobs()
    other.refresh_from_db()
    assert (other.state, other.details["note"]) == ("RESOLVED", "Done by phone")
    resolved = AuditEvent.objects.get(action="WORKFLOW_BPMS_INCIDENT_RESOLVED")
    assert (resolved.object_type, resolved.object_id, resolved.actor, resolved.metadata) == (
        "governance.processincident",
        str(other.pk),
        owner,
        {"reason": "Done by phone"},
    )

    cancel = reverse("management:process-instance-cancel", args=[first.pk])
    client.post(cancel, {"reason": " "})
    first.refresh_from_db()
    assert first.state == "RUNNING"
    response = client.post(cancel, {"reason": "Opened by mistake"})
    first.refresh_from_db()
    assert first.state == "TERMINATED" and f"{first.pk}/" in response.url
    assert "Only a running instance" in client.post(cancel, {"reason": "Again"}, follow=True).content.decode()


def test_instances_follow_process_visibility_and_operator_rights(
    client, actors, process, user_factory, other_unit
):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    instance = begin(owner, process, business_key="CASE-9")
    page_url = reverse("management:process-instance-detail", args=[instance.pk])
    cancel = reverse("management:process-instance-cancel", args=[instance.pk])

    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    assert client.get(page_url).status_code == 404
    assert client.post(cancel, {"reason": "No"}).status_code == 404
    assert "CASE-9" not in client.get(reverse("management:process-instance-list")).content.decode()

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    page = client.get(page_url).content.decode()
    assert "CASE-9" in page and cancel not in page
    assert "Only the process owner" in client.post(cancel, {"reason": "No"}, follow=True).content.decode()
    instance.refresh_from_db()
    assert instance.state == "RUNNING"


def test_instance_data_is_shown_only_to_operators(client, actors, process, user_factory):
    owner, manager = actors
    adopt(actors, process, flow_of(REVIEW))
    instance = begin(owner, process, business_key="CASE-9", variables={"taxpayer": "TAXPAYER-4411"})
    m.ProcessIncident.objects.create(
        instance=instance,
        token=instance.tokens.get(element_id="UT-0602"),
        element_id="UT-0602",
        kind="HTTP",
        message="The call answered HTTP 502.",
        details={"status": 502, "response": "ANSWER-9021", "note": "NOTE-5530"},
    )
    page_url = reverse("management:process-instance-detail", args=[instance.pk])
    data = ("TAXPAYER-4411", "ANSWER-9021", "NOTE-5530")

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    page = client.get(page_url).content.decode()
    assert "CASE-9" in page and "Running" in page  # the state and the business key
    assert "The call answered HTTP 502." in page and "BPM.UT-0602" in page  # the incident, where it is
    assert not any(value in page for value in data) and 'id="variables-heading"' not in page

    for operator in (owner, manager):  # the process owner, and whoever executes processes in its unit
        client.force_login(operator)
        page = client.get(page_url).content.decode()
        assert all(value in page for value in data) and 'id="variables-heading"' in page


def test_the_instance_list_filters_by_process_state_and_test(client, actors, process):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    begin(owner, process, business_key="REAL-1")
    test = begin(owner, process, business_key="TEST-1", is_test=True)
    engine.cancel(owner, test, reason="Done")
    client.force_login(owner)
    url = reverse("management:process-instance-list")

    def keys(**query):
        page = client.get(url, query).content.decode()
        return {key for key in ("REAL-1", "TEST-1") if key in page}

    assert keys() == {"REAL-1", "TEST-1"}
    assert keys(process=str(process.pk)) == {"REAL-1", "TEST-1"}
    assert keys(state="TERMINATED") == {"TEST-1"}
    assert keys(test="real") == {"REAL-1"}
    assert keys(test="test") == {"TEST-1"}


def test_a_planned_process_with_a_pilot_offers_only_test_runs(client, actors, process):
    implement(actors, process, flow_of(REVIEW))
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.PLANNED)
    client.force_login(actors[0])
    page = detail(client, process)
    assert "Executed outside the platform; a pilot version is being tested" in page
    assert 'name="test" checked required' in page
    assert "A planned process starts only test instances of its pilot version." in page
    client.post(reverse("management:process-instance-start", args=[process.pk]), {"test": "on"})
    assert m.ProcessInstance.objects.get().is_test


def test_another_unit_cannot_settle_incidents(client, actors, process, user_factory, other_unit):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    instance = begin(owner, process)
    task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="UT-0602").pk))
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    incident = instance.incidents.get()
    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    for name in ("process-incident-retry", "process-incident-resolve"):
        assert (
            client.post(reverse(f"management:{name}", args=[incident.pk]), {"note": "No"}).status_code == 404
        )
    incident.refresh_from_db()
    assert incident.state == "OPEN"


def test_the_owner_and_unit_of_an_executable_process_change_only_through_its_operators(
    client, actors, process, user_factory, other_unit
):
    owner, manager = actors
    unit = process.unit
    editor = process_editor(user_factory, unit, other_unit)
    documentary = another(process, "DOC")  # never deployed
    adopt(actors, process, flow_of(REVIEW))

    def edit(user, target, **changes):
        client.force_login(user)
        url = reverse("management:process-edit", args=[target.pk])
        target.refresh_from_db()
        data = {key: value for key, value in model_to_dict(target).items() if value is not None}
        return client.get(url), client.post(url, {**data, "name": "Renamed", **changes})

    page, posted = edit(editor, process, owner=editor.pk, unit=other_unit.pk)
    fields = page.context["form"].fields
    assert fields["owner"].disabled and fields["unit"].disabled
    assert "change the owner and unit of a process the platform executes" in page.content.decode()
    process.refresh_from_db()
    assert posted.status_code == 302 and process.name == "Renamed"  # the rest of the form still saves
    assert (process.owner, process.unit) == (owner, unit)

    page, posted = edit(editor, documentary, owner=editor.pk, unit=other_unit.pk)
    fields = page.context["form"].fields
    assert not fields["owner"].disabled and not fields["unit"].disabled
    documentary.refresh_from_db()
    assert (documentary.owner, documentary.unit) == (editor, other_unit)  # as before, when never deployed

    page, posted = edit(manager, process, owner=manager.pk)  # executes processes in the unit
    process.refresh_from_db()
    assert not page.context["form"].fields["owner"].disabled and process.owner == manager
