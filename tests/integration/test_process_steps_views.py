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

FIELDS = (
    "code",
    "name",
    "performer",
    "unit",
    "duration",
    "due_days",
    "due_in",
    "predecessors",
    "template",
    "decision",
)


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
        "steps-INITIAL_FORMS": sum(1 for row in rows if row.get("code")),  # saved rows come first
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


def test_a_new_draft_offers_rows_for_eight_steps_and_adds_more(actors, process, client):
    owner, _author = actors
    revision, code = draft_of(owner, process)
    client.force_login(owner)
    body = client.get(steps_url(process)).content.decode()
    assert 'name="steps-TOTAL_FORMS" value="8"' in body
    assert 'data-formset-empty="steps"' in body and 'name="steps-__prefix__-name"' in body
    assert 'data-formset-add="steps"' in body and "Add step" in body
    rows = [{"code": code, "name": "Step 1", "performer": "owner", "predecessors": "-", "duration": "1"}]
    rows += [{"name": f"Step {n}", "performer": "owner", "duration": "1"} for n in range(2, 9)]
    assert post_steps(client, process, revision, rows).status_code == 302
    revision.refresh_from_db()
    assert [step["name"] for step in bpm_steps.steps_from_xml(revision.xml)[0]] == [
        f"Step {n}" for n in range(1, 9)
    ]


def test_categories_and_process_groups_have_no_steps(actors, process, client):
    m.ITProcess.objects.filter(pk=process.pk).update(classification_level="PROCESS_GROUP")
    client.force_login(actors[0])
    assert "Edit steps" not in page(client, process)
    response = client.post(steps_url(process), {"operation": "open"}, follow=True)
    assert "Categories and process groups have no steps." in response.content.decode()
    assert not m.ProcessCycle.objects.filter(process=process).exists()
    m.ITProcess.objects.filter(pk=process.pk).update(classification_level="")
    revision, code = draft_of(actors[0], process)  # a draft made before it became a group
    m.ITProcess.objects.filter(pk=process.pk).update(classification_level="CATEGORY")
    assert client.get(steps_url(process)).status_code == 302
    post_steps(client, process, revision, [{"code": code, "name": "Renamed", "performer": "owner"}])
    revision.refresh_from_db()
    assert "Renamed" not in revision.xml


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


def test_saving_keeps_a_unit_template_and_decision_the_editor_does_not_offer(actors, process, client):
    from core.models import OrganizationUnit
    from work.models import TaskFieldDefinition, TaskTemplate

    owner, _author = actors
    revision, code = draft_of(owner, process)
    retired = TaskTemplate.objects.create(name="Old approval", active=False)
    TaskFieldDefinition.objects.create(
        template=retired, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    elsewhere = OrganizationUnit.objects.create(code="FAR", name="Far away unit")
    saved = {"unit": str(elsewhere.pk), "template": str(retired.pk), "decision": "approved"}
    step = {"code": code, "name": "Approve", "performer": "owner", **saved}
    revision = bpm.save_steps(owner, revision, steps=[step], responsibilities=[], version=revision.version)

    client.force_login(owner)
    body = client.get(steps_url(process)).content.decode()
    assert "Far away unit" in body and "Old approval" in body
    response = post_steps(client, process, revision, [{**step, "predecessors": "-"}])
    assert response.status_code == 302, response.content.decode()
    revision.refresh_from_db()
    kept = bpm_steps.steps_from_xml(revision.xml)[0][0]
    assert {key: kept[key] for key in saved} == saved


def test_categories_and_process_groups_do_not_define_steps(actors, process, client):
    owner, _author = actors
    client.force_login(owner)
    body = client.get(reverse("management:process-create")).content.decode()
    # Beside the classification level, not under "Additional information".
    assert body.index('id="id_classification_level"') < body.index('id="id_define_steps"')
    assert body.index('id="id_define_steps"') < body.index('id="id_unit"')
    assert "Additional information" not in body
    response = client.post(
        reverse("management:process-create"),
        {
            "code": "GROUP",
            "name": "Service operations",
            "description": "A group",
            "purpose": "Group processes",
            "category": process.category_id,
            "classification_level": m.ITProcess.ClassificationLevel.PROCESS_GROUP,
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
    group = m.ITProcess.objects.get(code="GROUP")
    assert response.url.startswith(reverse("management:process-detail", args=[group.pk]))
    assert not m.ProcessCycle.objects.filter(process=group).exists()


def test_a_draft_the_owner_cannot_publish_goes_to_review(actors, process, client):
    owner, author = actors
    revision, code = draft_of(author, process)
    step = {
        "code": code,
        "name": "Receive",
        "performer": "role:00000000-0000-0000-0000-000000000000",
    }  # no such role: it does not compile
    bpm.save_steps(author, revision, steps=[step], responsibilities=[], version=revision.version)

    client.force_login(author)
    body = page(client, process)
    assert "Submit for review" in body and "No active access role has this id." in body
    assert 'value="request"' not in body
    client.post(steps_url(process), {"operation": "request"})
    assert not Notification.objects.filter(recipient=owner).exists()


def test_readers_and_authors_cannot_decide_for_the_owner(actors, process, client, user_factory):
    owner, author = actors
    revision, _code = draft_of(author, process)
    cycle = revision.cycle
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    for operation in ("publish", "request", "discard"):
        client.post(steps_url(process), {"operation": operation, "version": revision.version})
    client.force_login(author)
    client.post(steps_url(process), {"operation": "publish", "version": revision.version})

    revision.refresh_from_db()
    cycle.refresh_from_db()
    assert (revision.state, cycle.state) == ("DRAFT", "DESIGN")
    assert not Notification.objects.filter(recipient=owner).exists()


def test_the_modeler_offers_the_steps_only_on_the_draft_they_edit(actors, process, client):
    owner, _author = actors
    older, _code = draft_of(owner, process)
    newer = bpm.create_revision(owner, older.cycle, "TO_BE", parent=older)
    client.force_login(owner)
    banner = "This process can also be edited as steps."
    assert banner in client.get(reverse("management:bpm-model", args=[newer.pk])).content.decode()
    assert banner not in client.get(reverse("management:bpm-model", args=[older.pk])).content.decode()
