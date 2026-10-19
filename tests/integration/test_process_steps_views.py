"""The process page as the one place to manage a simplified process: its steps, versions and publication."""

import json
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, Role
from governance import models as m
from governance.services import bpm, bpm_steps
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, simple

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

FIELDS = ("code", "name", "performer", "unit", "duration", "due_days", "due_in", "predecessors", "template")


def page(client, process):
    return client.get(reverse("management:process-detail", args=[process.pk])).content.decode()


def steps_url(process):
    return reverse("management:process-steps", args=[process.pk])


def post_steps(client, process, revision, rows, *, version=None):
    """The steps editor's form: ``rows`` are dicts of its fields (missing ones blank)."""
    data = {
        "operation": "save",
        "version": revision.version if version is None else version,
        "steps-TOTAL_FORMS": len(rows),
        "steps-INITIAL_FORMS": 0,
        "steps-MIN_NUM_FORMS": 0,
        "steps-MAX_NUM_FORMS": 1000,
        "responsibilities-TOTAL_FORMS": 0,
        "responsibilities-INITIAL_FORMS": 0,
        "responsibilities-MIN_NUM_FORMS": 0,
        "responsibilities-MAX_NUM_FORMS": 1000,
    }
    for index, row in enumerate(rows):
        for field in FIELDS:
            data[f"steps-{index}-{field}"] = row.get(field, "")
    return client.post(steps_url(process), data)


def draft_of(owner, process):
    """The simplified edit's draft, with its one seeded step's code."""
    revision = bpm.steps_draft(owner, process)
    return revision, bpm_steps.steps_from_xml(revision.xml)[0][0]["code"]


def test_the_process_page_shows_the_steps_and_what_each_role_may_do(actors, process, client, user_factory):
    owner, author = actors
    revision, _code = draft_of(owner, process)

    client.force_login(owner)
    body = page(client, process)
    for anchor in ("#overview", "#model", "#versions", "#execution", "#monitoring", "#improvement"):
        assert f'href="{anchor}"' in body
    assert process.name in body  # the seeded step, performed by the owner
    assert "Process owner" in body
    assert "Edit steps" in body and "Open in modeler" in body
    assert "Simplified edit" in body
    assert 'value="publish"' in body and 'value="request"' not in body

    client.force_login(author)
    body = page(client, process)
    assert "Edit steps" in body and 'value="request"' in body and 'value="publish"' not in body
    assert "Only the process owner publishes a list of steps without review." in body
    assert 'value="discard"' in body

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    body = page(client, process)
    assert process.name in body and "Edit steps" not in body
    assert 'value="publish"' not in body and 'value="request"' not in body


def test_a_model_outside_the_steps_profile_says_why_and_offers_the_modeler(actors, process, client):
    owner, _author = actors
    revision, _code = draft_of(owner, process)
    xml = definitions(
        chain(
            ("startEvent", "SE-0001"),
            ("exclusiveGateway", "GX-0007"),
            ("userTask", "UT-0002", {"govtic__performer": "owner", "name": "Review"}),
            ("endEvent", "EE-0099"),
        )
    )
    revision = bpm.save_revision(owner, revision, xml=xml, version=revision.version)

    client.force_login(owner)
    body = page(client, process)
    assert "Uses Exclusive Gateway" in body
    assert reverse("management:bpm-model", args=[revision.pk]) in body
    response = client.get(steps_url(process))
    assert response.status_code == 200
    assert "Uses Exclusive Gateway" in response.content.decode()
    assert "steps-TOTAL_FORMS" not in response.content.decode()  # nothing to edit as steps


def test_a_new_process_opens_its_steps_editor(actors, process, client):
    owner, _author = actors
    client.force_login(owner)
    assert client.get(reverse("management:process-create")).context["form"]["define_steps"].initial is True
    response = client.post(
        reverse("management:process-create"),
        {
            "code": "NEW",
            "name": "Equipment loan",
            "description": "Lending equipment",
            "purpose": "Lend quickly",
            "category": process.category_id,
            "unit": process.unit_id,
            "owner": owner.pk,
            "criticality": m.Criticality.MEDIUM,
            "lifecycle": m.Lifecycle.PLANNED,
            "inputs": "Request",
            "outputs": "Loan",
            "next_review": (timezone.localdate() + timedelta(days=90)).isoformat(),
            "define_steps": "on",
        },
    )
    created = m.ITProcess.objects.get(code="NEW")
    assert response.status_code == 302 and response.url.startswith(steps_url(created))
    cycle = m.ProcessCycle.objects.get(process=created)
    assert (cycle.light, cycle.state) == (True, "DESIGN")
    body = client.get(steps_url(created)).content.decode()
    assert "steps-TOTAL_FORMS" in body and "Equipment loan" in body


def test_the_steps_editor_saves_a_fork(actors, process, client):
    owner, _author = actors
    revision, code = draft_of(owner, process)
    client.force_login(owner)
    assert client.get(steps_url(process)).status_code == 200

    response = post_steps(
        client,
        process,
        revision,
        [
            {"code": code, "name": "Receive", "performer": "owner", "predecessors": "-", "duration": "2"},
            {"name": "Check stock", "performer": "starter", "predecessors": "1", "due_days": "3"},
            {"name": "Notify", "performer": "owner", "predecessors": "1"},
        ],
    )
    assert response.status_code == 302, response.content.decode()
    revision.refresh_from_db()
    steps = {step["name"]: step for step in bpm_steps.steps_from_xml(revision.xml)[0]}
    receive = steps["Receive"]["code"]
    assert receive == code and steps["Receive"]["duration"] == 2
    assert steps["Check stock"]["predecessors"] == [receive] == steps["Notify"]["predecessors"]
    assert steps["Check stock"]["due_in"] == "P3D"
    assert bpm_steps.steps_from_xml(revision.xml)[2] == []


def test_the_steps_editor_reports_errors_on_their_row_or_the_form(actors, process, client):
    owner, author = actors
    revision, code = draft_of(owner, process)
    client.force_login(owner)
    unknown = post_steps(
        client,
        process,
        revision,
        [{"code": code, "name": "Receive", "performer": "owner", "predecessors": "7"}],
    )
    assert unknown.status_code == 200
    assert "depends on unknown step 7" in unknown.content.decode()

    loop = post_steps(
        client,
        process,
        revision,
        [
            {"code": code, "name": "Receive", "performer": "owner", "predecessors": "2"},
            {"name": "Check", "performer": "owner", "predecessors": "1"},
        ],
    )
    assert "form a dependency cycle" in loop.content.decode()
    assert 'role="alert"' in loop.content.decode()

    stale = revision.version
    bpm.save_steps(
        author,
        revision,
        steps=[{"code": code, "name": "Elsewhere", "performer": "owner"}],
        responsibilities=[],
        version=stale,
    )
    conflict = post_steps(
        client, process, revision, [{"code": code, "name": "Receive", "performer": "owner"}], version=stale
    )
    assert "Another editor saved this model" in conflict.content.decode()
    revision.refresh_from_db()
    assert bpm_steps.steps_from_xml(revision.xml)[0][0]["name"] == "Elsewhere"


def test_the_owner_publishes_from_the_process_page(
    actors, process, client, django_capture_on_commit_callbacks
):
    owner, _author = actors
    revision, _code = draft_of(owner, process)
    client.force_login(owner)
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(steps_url(process), {"operation": "publish", "version": revision.version})
    assert response.status_code == 302
    revision.refresh_from_db()
    assert revision.state == "APPROVED" and bpm.latest_baseline(process) == revision
    body = page(client, process)
    assert "Published by the owner" in body
    assert 'value="publish"' not in body  # nothing left to publish
    # A stale version is refused with the reason, nothing published.
    draft, _code = draft_of(owner, process)
    response = client.post(
        steps_url(process), {"operation": "publish", "version": draft.version - 1}, follow=True
    )
    assert "Reload the model before this decision." in response.content.decode()
    assert m.ProcessModelRevision.objects.get(pk=draft.pk).state == "DRAFT"


def test_an_author_asks_the_owner_and_may_discard_the_simplified_edit(actors, process, client):
    owner, author = actors
    revision, _code = draft_of(author, process)
    client.force_login(author)
    response = client.post(steps_url(process), {"operation": "request"})
    assert response.status_code == 302
    assert Notification.objects.filter(recipient=owner).exists()

    cycle = revision.cycle
    response = client.post(steps_url(process), {"operation": "discard", "version": cycle.version})
    assert response.status_code == 302
    cycle.refresh_from_db()
    assert cycle.state == "CANCELLED"


def test_the_modeler_offers_the_steps_and_says_when_a_save_leaves_them(actors, process, client):
    owner, _author = actors
    revision, _code = draft_of(owner, process)
    client.force_login(owner)
    body = client.get(reverse("management:bpm-model", args=[revision.pk])).content.decode()
    assert "This process can also be edited as steps." in body and steps_url(process) in body

    url = reverse("management:bpm-model-data", args=[revision.pk])
    gateway = definitions(
        chain(
            ("startEvent", "SE-0001"),
            ("exclusiveGateway", "GX-0007"),
            ("userTask", "UT-0002", {"govtic__performer": "owner", "name": "Review"}),
            ("endEvent", "EE-0099"),
        )
    )
    still = client.post(
        url, json.dumps({"xml": simple(), "version": revision.version}), content_type="application/json"
    ).json()
    assert "notice" not in still
    left = client.post(
        url, json.dumps({"xml": gateway, "version": still["version"]}), content_type="application/json"
    ).json()
    assert left["notice"] == "The model is no longer a list of steps: from now on it is edited here."


def test_the_steps_editor_warns_when_the_modeler_drew_the_diagram(actors, process, client):
    owner, _author = actors
    revision, _code = draft_of(owner, process)
    client.force_login(owner)
    assert "Saving here rearranges the diagram." not in client.get(steps_url(process)).content.decode()
    bpm.save_revision(owner, revision, xml=simple(), version=revision.version)  # no diagram positions
    assert "Saving here rearranges the diagram." in client.get(steps_url(process)).content.decode()
