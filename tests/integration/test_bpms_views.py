import json
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape

from core.models import AccessRole, AuditEvent, Capability, OrganizationUnit, Role, RoleAssignment
from governance import models as m
from governance.management_views.process_instances import _variables, start_records
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another, approve, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import (
    adopt,
    conditional,
    implement,
    new_task,
    process_editor,
    record_event,
    run_jobs,
    wait,
)
from tests.support.client import without_analysis_html
from tests.support.frontend import has_control
from work.models import Task, TaskFieldDefinition, TaskFollower, TaskTemplate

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


def test_the_start_button_and_page_follow_permission_and_blockers(client, actors, process, user_factory):
    owner = actors[0]
    deployment = adopt(actors, process, flow_of(REVIEW))
    start_url = reverse("management:process-instance-start", args=[process.pk])
    viewer = user_factory(role=Role.VIEWER, unit=process.unit)
    client.force_login(viewer)
    page = detail(client, process)
    assert start_url not in page and deployment.revision.semver in page
    assert "Started by a person" in page  # the start trigger in words
    assert client.get(start_url).status_code == 403

    client.force_login(owner)
    page = without_analysis_html(detail(client, process))
    # The execution summary leads to the selected start event.
    assert has_control(
        page,
        "Start instance",
        tag="a",
        href=f"{start_url}?element=SE-0601",
        **{"class": "ui-button ui-button-primary"},
    )
    form = client.get(start_url).content.decode()
    assert 'name="business_key"' in form and "Reference (optional)" in form and 'name="test"' in form
    assert (
        "Its tasks go to the real performers, titled “Test · …”; its notify steps reach only you, and its "
        "incidents also the process owner." in form
    )
    # The reference names the case wherever its tasks are listed and in the audit trail.
    assert (
        escape("Names the case in its tasks' titles, such as a protocol number. Don't use personal data.")
        in form
    )
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    page = detail(client, process)
    blocked = "A suspended or retiring process starts no new instances."
    assert blocked in page and f'disabled title="{blocked}"' in page and start_url not in page
    form = client.get(start_url).content.decode()
    assert blocked in form and 'name="business_key"' not in form
    client.post(start_url, {"business_key": "CASE-1"})
    assert not m.ProcessInstance.objects.exists()

    client.force_login(viewer)
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.ACTIVE)
    refused = client.post(start_url, follow=True).content.decode()
    assert "Only the process owner or its managers" in refused and not m.ProcessInstance.objects.exists()


def test_the_start_page_takes_the_fields_of_its_start_form_as_typed_variables(client, actors, process):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Request")
    for key, label, kind, required in (("amount", "Amount", "NUMBER", True), ("due", "Due", "DATE", False)):
        TaskFieldDefinition.objects.create(
            template=template, key=key, label=label, field_type=kind, required=required
        )
    asked = element("startEvent", "SE-0601", name="Request received", govtic__template=str(template.pk))
    complaint = chain(("startEvent", "SE-0611", {"name": "Complaint"}), ("endEvent", "EE-0619"))
    adopt(actors, process, definitions(chain(asked, REVIEW, ("endEvent", "EE-0699")) + complaint))
    start_url = reverse("management:process-instance-start", args=[process.pk])
    client.force_login(owner)
    # Two start events a person starts: each one links to its own form, here and on the process page.
    links = [
        (f'href="{start_url}?element={ident}">', name)
        for ident, name in (("SE-0601", "Request received"), ("SE-0611", "Complaint"))
    ]
    page = without_analysis_html(client.get(start_url).content.decode())
    assert all(f"{link}{name}</a>" in page for link, name in links) and 'name="cf_amount"' not in page
    page = without_analysis_html(detail(client, process))
    assert all(
        has_control(
            page, f"Start instance · {name}", tag="a", href=link.removeprefix('href="').removesuffix('">')
        )
        for link, name in links
    )
    form = client.get(start_url, {"element": "SE-0601"}).content.decode()
    assert 'name="cf_amount"' in form and 'name="cf_due"' in form and "Request received" in form
    assert 'name="cf_amount"' not in client.get(start_url, {"element": "SE-0611"}).content.decode()

    refused = client.post(f"{start_url}?element=SE-0601", {"business_key": "REQ-1", "cf_due": "2026-11-02"})
    assert refused.status_code == 200 and "This field is required." in refused.content.decode()
    assert not process.instances.exists()
    response = client.post(
        f"{start_url}?element=SE-0601", {"business_key": "REQ-1", "cf_amount": "1200", "cf_due": "2026-11-02"}
    )
    instance = process.instances.get()
    assert response.url.startswith(reverse("management:process-instance-detail", args=[instance.pk]))
    # Typed as the fields are: a number, a date as ISO text.
    assert (instance.business_key, instance.variables) == ("REQ-1", {"amount": 1200, "due": "2026-11-02"})
    client.post(f"{start_url}?element=SE-0611", {"business_key": "REQ-2"})
    assert process.instances.get(business_key="REQ-2").variables == {}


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
    assert '<th scope="col">Time taken</th>' in page  # the history column, not a validity's "Duration"
    assert reverse("management:task-detail", args=[task.pk]) in page
    assert "amount" in page and "12" in page and "x" * 300 in page  # values are shown whole
    config = json.loads(page.split('id="bpm-config" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert config["overlays"] == {"UT-0602": 1} and config["done"] == ["SE-0601", "SF-06010602"]
    assert config["incidents"] == []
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


def test_manual_start_confirms_the_selected_pilot_version_and_fields(client, actors, process):
    from governance.services import bpm

    owner, reviewer = actors
    live = adopt(actors, process, flow_of(REVIEW))
    cycle = process.bpm_cycles.get()
    bpm.transition(
        reviewer, cycle, "verify", evidence="Measured operation", version=cycle.version, outcome="EFFECTIVE"
    )
    template = TaskTemplate.objects.create(name="Pilot start")
    TaskFieldDefinition.objects.create(
        template=template, key="ticket", label="Pilot ticket", field_type="TEXT", required=True
    )
    pilot_start = element("startEvent", "SE-0611", name="Pilot intake", govtic__template=str(template.pk))
    pilot_review = ("userTask", "UT-0612", {"govtic__performer": "owner", "name": "Pilot review"})
    second_start = chain(("startEvent", "SE-0621"), ("endEvent", "EE-0629"))
    cycle, _delivery = implement(
        actors, process, definitions(chain(pilot_start, pilot_review, ("endEvent", "EE-0619")) + second_start)
    )
    pilot = m.ProcessDeployment.objects.get(revision=cycle.selected)
    client.force_login(owner)
    route = reverse("management:process-instance-start", args=[process.pk])

    live_form = client.get(route)
    assert live_form.context["process_version"] == live.revision.semver
    assert "cf_ticket" not in live_form.context["form"].fields
    assert {"url": f"{route}?test=1", "label": "Prepare test run"} in live_form.context["heading_links"]

    choose = client.get(f"{route}?test=1")
    url = next(link["url"] for link in choose.context["heading_links"] if link["label"] == "Pilot intake")
    params = parse_qs(urlsplit(url).query)
    assert params["test"] == ["1"] and params["element"][0] in engine.person_starts(pilot)
    pilot_form = client.get(url)
    assert pilot_form.context["process_version"] == pilot.revision.semver
    assert "Pilot review" in pilot_form.text and "Pilot ticket" in pilot_form.text
    assert pilot_form.context["form"]["deployment"].value() == str(pilot.pk)

    data = {"test": "True", "cf_ticket": "PILOT-1"}
    stale = client.post(url, data | {"deployment": live.pk}, follow=True)
    assert "The process deployment changed." in stale.text and not process.instances.exists()
    assert client.post(url, data | {"deployment": pilot.pk}).status_code == 302
    instance = process.instances.get()
    assert instance.is_test and instance.deployment == pilot and instance.variables == {"ticket": "PILOT-1"}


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
    # Under the reasons of Suspend instance and Cancel instance and the note of Resolve: the trail keeps them.
    assert page.count("Don't write case or personal data here: it is kept in the audit trail.") == 3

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
    assert "CASE-9" not in page and cancel not in page
    assert (
        "CASE-9"
        not in client.get(reverse("management:process-instance-list"), {"q": "CASE"}).content.decode()
    )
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
    assert "CASE-9" not in page and "Running" in page  # the state, never the reference or data
    assert "The call answered HTTP 502." in page and "BPM.UT-0602" in page  # the incident, where it is
    assert not any(value in page for value in data) and 'id="variables-heading"' not in page

    for operator in (owner, manager):  # the process owner, and whoever executes processes in its unit
        client.force_login(operator)
        page = client.get(page_url).content.decode()
        assert "CASE-9" in page and all(value in page for value in data) and 'id="variables-heading"' in page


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
    assert "A planned process starts only test instances of its pilot version." in page
    start_url = reverse("management:process-instance-start", args=[process.pk])
    form = client.get(start_url)
    test = form.context["form"]["test"]
    assert test.field.required and test.value() is True  # ticked, and the page says why
    assert "A planned process starts only test instances of its pilot version." in form.content.decode()
    client.post(start_url, {"test": "on"})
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


def test_the_admin_keeps_the_owner_and_unit_of_an_executable_process_for_its_operators(
    rf, actors, process, user_factory
):
    from django.contrib import admin

    manager = actors[1]  # executes processes in the unit
    editor = process_editor(user_factory, process.unit)
    documentary = another(process, "DOC")  # never deployed
    adopt(actors, process, flow_of(REVIEW))
    model_admin = admin.site._registry[m.ITProcess]

    def readonly(user, obj):
        request = rf.get("/admin/")
        request.user = user
        return set(model_admin.get_readonly_fields(request, obj)) & {"owner", "unit"}

    assert readonly(editor, process) == {"owner", "unit"}
    assert not readonly(manager, process) | readonly(editor, documentary) | readonly(editor, None)


def test_start_triggers_are_listed_in_words_with_the_endpoint_of_a_message_start_apart(
    client, actors, process
):
    renew = element(
        "startEvent",
        "SE-0801",
        conditional("SE-0801", "record.current_value > 100000"),
        govtic__objectType="governance.contract",
        govtic__trigger="state:renewal_decision:RENEW",
    )
    paid = element(
        "startEvent", "SE-0811", '<bpmn:messageEventDefinition id="MED_0811" messageRef="MSG-0001" />'
    )
    dated = element(
        "startEvent",
        "SE-0821",
        conditional("SE-0821"),
        govtic__objectType="governance.contract",
        govtic__trigger="date:current_end_date:-90",
    )
    adopt(
        actors,
        process,
        definitions(
            chain(renew, ("endEvent", "EE-0809"))
            + chain(paid, ("endEvent", "EE-0819"))
            + chain(dated, ("endEvent", "EE-0829")),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        ),
    )
    client.force_login(actors[0])
    page = detail(client, process)
    assert (
        "<p>Record event: Contract · Renewal decision becomes · Renew · when record.current_value &gt; 100000</p>"
        in page
    )
    # When the daily job looks for the records whose day came (core.scheduler.DATE_STARTS_AT, local time).
    assert (
        "<p>Record event: Contract · 90 days before current end date (checked daily at midnight)</p>" in page
    )
    endpoint = reverse("itprocess-messages", args=[process.pk])
    assert (
        f'<p>Message: paid<span class="block text-sm text-muted"><code>POST {endpoint}</code></span></p>'
        in page
    )


def test_operators_start_a_record_event_for_a_record_it_reaches_that_they_read_and_read_why_one_does_not(
    client, actors, process, user_factory, other_unit
):
    owner = actors[0]
    template, other = TaskTemplate.objects.create(name="Intake"), TaskTemplate.objects.create(name="Other")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    # Saved before the version goes live: no event starts them.
    accepted = new_task(owner, title="Accepted request", template=template, custom_values={"approved": "yes"})
    refused = new_task(owner, title="Refused request", template=template, custom_values={"approved": "no"})
    unrelated = new_task(owner, title="Unrelated request", template=other)
    engine_task = new_task(
        owner,
        title="Engine task",
        template=template,
        source_type=engine.SOURCE,
        source_object_id="x",
        source_key=f"{engine.SOURCE}:x:UT-0001",
    )
    # Tasks the owner reads that the event does not reach: of another root unit, and of the unit above.
    role, above = owner.role_assignments.get().role, OrganizationUnit.objects.create(code="ROOT", name="Root")
    process.unit.parent = above
    process.unit.save()
    for where in (other_unit, above):
        RoleAssignment.objects.create(user=owner, role=role, unit=where)
    elsewhere = Task.objects.create(
        unit=other_unit, assignee=owner, title="Sibling request", template=template
    )
    upper = Task.objects.create(unit=above, assignee=owner, title="Upper request", template=template)
    adopt(
        actors,
        process,
        record_event("work.task", "created", template=template, condition="record.fields.approved == 'yes'"),
    )
    page_url = reverse("management:process-detail", args=[process.pk])
    start_url = reverse("management:process-instance-start", args=[process.pk])

    def start(record, **data):
        return client.post(start_url, {"element": "SE-0801", "record": record, **data}, HTTP_REFERER=page_url)

    client.force_login(owner)
    page = detail(client, process)
    assert "Start for this record" in page
    assert all(f'value="{task.pk}">{task.title}</option>' in page for task in (accepted, refused))
    assert not any(str(task.pk) in page for task in (unrelated, engine_task, elsewhere, upper))
    # A record the event would not start the process for: the reason, as a message.
    refusal = client.get(start(refused.pk).url).content.decode()
    assert "The condition does not hold." in refusal and not process.instances.exists()
    # Records outside the trigger's template, the engine's tasks, other units, or no record: not found.
    for record in (unrelated.pk, engine_task.pk, elsewhere.pk, upper.pk, "not-an-id"):
        assert start(record).status_code == 404
    assert client.post(start_url, {"element": "EE-0809", "record": accepted.pk}).status_code == 404
    with pytest.raises(ValidationError, match="Choose one of the start events that a person starts."):
        engine.start(owner, process, element_id="SE-0801")  # as the API asks: an event start takes its record

    response = start(accepted.pk, test="on")  # a pilot run, with the record as the event would give it
    instance = process.instances.get()
    assert response.url.startswith(reverse("management:process-instance-detail", args=[instance.pk]))
    assert (instance.is_test, instance.started_by, instance.business_key, instance.subject_id) == (
        True,
        owner,
        str(accepted.pk),
        str(accepted.pk),
    )
    record = instance.variables["record"]
    assert (record["label"], record["fields"]) == ("Accepted request", {"approved": "yes"})

    # Only operators get the form, and only with the records they read.
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    page = detail(client, process)
    assert "Start for this record" not in page and "Accepted request" not in page
    role = AccessRole.objects.create(code="PROCESS_OPERATOR", name="Operate processes")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    operator = user_factory(role=None)
    RoleAssignment.objects.create(user=operator, role=role, unit=process.unit)
    assert engine.can_start_manually(operator, process)
    client.force_login(operator)
    page = detail(client, process)
    assert "Start for this record" not in page and str(accepted.pk) not in page  # reads no tasks: no form
    assert "No record of this type that you can read is within reach of this process." in page
    assert start(accepted.pk).status_code == 404


def test_a_start_by_hand_takes_a_record_as_its_event_leaves_it_and_makes_up_for_a_missed_event(
    client, actors, process
):
    owner = actors[0]
    today = timezone.localdate()
    # Saved before the version goes live: their events started nothing.
    done = new_task(owner, title="Done request", status="DONE", due_date=today)
    pending = new_task(owner, title="Pending request", due_date=today - timedelta(days=100))
    dated = element(
        "startEvent",
        "SE-0802",
        conditional("SE-0802"),
        govtic__objectType="work.task",
        govtic__trigger="date:due_date:0",
    )
    person = chain(("startEvent", "SE-0601"), ("endEvent", "EE-0699"))
    adopt(
        actors,
        process,
        record_event("work.task", "state:status:DONE", extra=chain(dated, ("endEvent", "EE-0819")) + person),
    )
    start_url = reverse("management:process-instance-start", args=[process.pk])
    page_url = reverse("management:process-detail", args=[process.pk])

    def refusal(record, element_id):
        response = client.post(start_url, {"element": element_id, "record": record.pk}, HTTP_REFERER=page_url)
        return client.get(response.url).content.decode()

    client.force_login(owner)
    # A record without the state its event names, and an ended one for a date event, as the daily job skips it.
    assert "The record does not match the event: Task · Status becomes · Completed." in refusal(
        pending, "SE-0801"
    )
    assert "Date events skip ended records (Status: Completed)." in refusal(done, "SE-0802")
    assert not process.instances.exists()
    # Real runs, for the events they missed: a date event's day is not checked, as a recovery may be late.
    for record, element_id in ((done, "SE-0801"), (pending, "SE-0802")):
        client.post(start_url, {"element": element_id, "record": record.pk})
    assert set(process.instances.values_list("subject_id", "business_key", "is_test")) == {
        (str(done.pk), str(done.pk), False),
        (str(pending.pk), str(pending.pk), False),
    }
    # A start event that takes no record (a pilot's, where the live version's took one) refuses one.
    with pytest.raises(ValidationError, match="This start event does not start the process for records of"):
        engine.start(owner, process, element_id="SE-0601", subject=done)
    assert process.instances.count() == 2


def test_instance_titles_and_waited_records_are_shown_to_operators_and_references_to_the_others(
    client, actors, process, user_factory
):
    owner = actors[0]
    adopt(
        actors,
        process,
        record_event("work.task", "created", then=(wait("IC-0802", "work.task", "state:status:DONE"),)),
    )
    task = new_task(owner, title="Purchase request")
    run_jobs()
    instance = process.instances.get()
    urls = (
        reverse("management:process-instance-list"),
        reverse("management:process-detail", args=[process.pk]),
        reverse("management:process-instance-detail", args=[instance.pk]),
    )
    client.force_login(owner)
    for url in urls[:2]:
        page = client.get(url).content.decode()
        assert '<th scope="col">Title</th>' in page and re.search(
            r"<td(?:\s[^>]*)?>Purchase request</td>", page
        )
    page = client.get(urls[2]).content.decode()
    assert "<h1>Purchase request</h1>" in page
    assert "Task · Status becomes · Completed — Purchase request</li>" in page

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    pages = [client.get(url).content.decode() for url in urls]
    assert not any("Purchase request" in page or str(task.pk) in page for page in pages)
    assert all(
        '<th scope="col">Reference</th>' in page and re.search(r"<td(?:\s[^>]*)?>—</td>", page)
        for page in pages[:2]
    )
    assert f"<h1>{process.name}</h1>" in pages[2] and "Task · Status becomes · Completed</li>" in pages[2]


def test_open_source_record_is_offered_only_to_operators_who_may_open_the_record(
    client, actors, process, user_factory
):
    """The link to the record the instance is about, which its own page decides to open: a reader never gets
    it, nor an operator who may not open that record (here an operator who reads no tasks)."""
    owner = actors[0]
    adopt(actors, process, record_event("work.task", "created"))
    new_task(owner, title="Purchase request")
    run_jobs()
    url = reverse("management:process-instance-detail", args=[process.instances.get().pk])
    role = AccessRole.objects.create(code="PROCESS_OPERATOR", name="Operate processes")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    operator = user_factory(role=None)
    RoleAssignment.objects.create(user=operator, role=role, unit=process.unit)
    reader = user_factory(role=Role.VIEWER, unit=process.unit)
    for viewer, shown in ((owner, True), (operator, False), (reader, False)):
        client.force_login(viewer)
        assert ("Open source record" in client.get(url).content.decode()) is shown


def test_a_draft_saves_with_its_problems_which_the_page_lists_and_a_submission_names_one_by_one(
    client, actors, process
):
    owner, reviewer = actors
    cycle = start(owner, process)
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    revision = cycle.revisions.get(purpose="TO_BE")
    client.force_login(owner)
    endpoint = reverse("management:bpm-model-data", args=[revision.pk])

    def save(xml):
        revision.refresh_from_db()
        body = json.dumps({"version": revision.version, "xml": xml})
        response = client.post(endpoint, body, content_type="application/json")
        assert response.status_code == 200, response.content
        return response.json()["problems"]

    unassigned = ("userTask", "UT-0602", {"name": "Review"})
    performer = "Review (UT-0602): Choose who performs this task."
    action = "ST-0603: Choose the action of this service task."
    assert save(flow_of(unassigned, ("serviceTask", "ST-0603"))) == [
        {"element": "UT-0602", "text": performer},
        {"element": "ST-0603", "text": action},
    ]
    page = client.get(reverse("management:bpm-model", args=[revision.pk]))
    assert [p["element"] for p in page.context["editor_config"]["problems"]] == ["UT-0602", "ST-0603"]
    assert (
        f'<button type="button" class="bpm-problem" data-element="UT-0602">{performer}</button>' in page.text
    )
    # Approval refuses the same problems, each its own item.
    revision.refresh_from_db()
    refused = client.post(
        reverse("management:bpm-model", args=[revision.pk]),
        {"operation": "submit", "version": revision.version},
    ).text
    assert f"<li>{performer}</li>" in refused and f"<li>{action}</li>" in refused
    assert save(flow_of(REVIEW)) == []
    page = client.get(reverse("management:bpm-model", args=[revision.pk])).text
    assert "<p data-bpm-problems-none>No problems in the saved model.</p>" in page
    assert save(flow_of(REVIEW).replace('isExecutable="true"', 'isExecutable="false"')) is None


def test_a_date_event_starts_by_hand_only_for_a_record_with_its_date(actors, process):
    owner = actors[0]
    dated = element(
        "startEvent",
        "SE-0802",
        conditional("SE-0802"),
        govtic__objectType="work.task",
        govtic__trigger="date:due_date:0",
    )
    adopt(actors, process, definitions(chain(dated, ("endEvent", "EE-0819"))))
    undated = new_task(owner, title="Undated request")
    due = new_task(owner, title="Due request", due_date=timezone.localdate())
    trigger = m.ProcessStartTrigger.objects.get(element_id="SE-0802")
    offered = set(start_records(owner, process, trigger))
    assert due in offered and undated not in offered  # the picker offers only dated records
    with pytest.raises(ValidationError, match="The record has no “Due date”."):
        engine.start(owner, process, element_id="SE-0802", subject=undated)
    assert not process.instances.exists()


def summary_rows(page):
    return [(row["code"], row["kind"], row["settings"]) for row in page.context["run_summary"]]


def test_whoever_reads_an_executable_model_sees_what_it_will_do_and_else_its_problems(
    client, actors, process, user_factory
):
    from governance.services import bpm

    owner, reviewer = actors
    cycle = start(owner, process)
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    revision = cycle.revisions.get(purpose="TO_BE")
    url = reverse("management:bpm-model", args=[revision.pk])
    unassigned = ("userTask", "UT-0602", {"name": "Review"})
    revision = bpm.save_revision(owner, revision, xml=flow_of(unassigned), version=revision.version)
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    page = client.get(url)  # a reader of a model that does not compile: its problems instead
    assert not (page.context["editable"] or page.context["can_approve"])
    assert page.context["run_summary"] is None and "What this process will do" not in page.text
    assert (  # in the list the page renders, not only in the editor's configuration
        '<li><button type="button" class="bpm-problem" data-element="UT-0602">'
        "Review (UT-0602): Choose who performs this task.</button></li>"
    ) in page.text

    revision = bpm.save_revision(owner, revision, xml=flow_of(REVIEW), version=revision.version)
    bpm.refer(owner, cycle, kind="task", reason="Implement the approved procedure", create=True)
    bpm.model_decision(owner, revision, "submit", "", revision.version)
    client.force_login(reviewer)
    page = client.get(url)  # in review: the reviewer reads what approving it puts in place
    assert page.context["can_approve"]
    assert summary_rows(page) == [
        ("SE-0601", "Start Event", [("Starts on", "A person or the API")]),
        ("UT-0602", "User Task", [("Performer", "Process owner"), ("Unit", str(process.unit))]),
        ("EE-0699", "End Event", []),
    ]
    assert '<h2 id="run-summary-heading">What this process will do</h2>' in page.text
    assert '<dt class="text-sm text-muted">Performer</dt><dd>Process owner</dd>' in page.text
    # The saved activity list names each element's kind as the panel does, not by its XML tag.
    assert "<strong>Review</strong> · User Task" in page.text
    assert "<strong>SF-06010602</strong> · Sequence Flow" in page.text and "· userTask" not in page.text


def test_a_path_without_a_condition_still_has_a_value_to_read():
    from django.template.loader import render_to_string

    row = {"code": "GP-0004", "name": "", "kind": "Parallel Gateway", "settings": [("→ Pay (ST-0005)", "")]}
    html = render_to_string("management/_process_run_summary.html", {"run_summary": [row]})
    assert '<dt class="text-sm text-muted">→ Pay (ST-0005)</dt><dd>—</dd>' in html  # a dt always has its dd


def test_the_execution_section_says_what_the_version_in_force_will_do(client, actors, process, user_factory):
    adopt(actors, process, flow_of(REVIEW))
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))  # a reader: no instance data in it
    page = detail(client, process)
    assert '<details class="mt-4">\n    <summary>What this process will do</summary>' in page
    assert (
        '<span class="record-code" translate="no">UT-0602</span> · Review</td>\n'
        '      <td data-label="Kind">User Task</td>' in page
    )
    assert "<dd>Process owner</dd>" in page


def test_the_cycle_links_what_the_version_will_do_before_its_adoption(client, actors, process):
    from tests.support.planning_helpers import plan_execution
    from work import services as work

    owner, reviewer = actors
    cycle, delivery = implement(actors, process, flow_of(REVIEW))
    url = reverse("management:bpm-model", args=[cycle.selected_id]) + "#run-summary"
    text = "Review what this process will do before adopting it"

    def guidance():
        page = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
        assert [str(issue) for issue in page.context["next_action"]["pending"] if issue.url == url] == [text]
        assert f'#run-summary">{text}</a>' in page.text  # linked
        return page.context["next_action"]

    client.force_login(owner)
    assert guidance()["action"] == "Complete the delivery work required before adoption"
    # Once nothing blocks the adoption, whoever reads the cycle is still led to it, deciding or not.
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=owner, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=owner, task=task, target_status="DONE")
    client.force_login(reviewer)
    assert guidance()["can_act"] is False


def performer_in(process, user_factory):
    """Someone who carries out tasks in the process unit and reads nothing else."""
    performs = AccessRole.objects.create(code="PERFORMER", name="Performer")
    performs.capabilities.add(
        *Capability.objects.filter(code__in=["management.tasks.read", "management.tasks.execute"])
    )
    performer = user_factory(role=None)
    RoleAssignment.objects.create(user=performer, role=performs, unit=process.unit)
    return performer


def test_a_process_task_names_its_origin_and_links_its_instance_only_for_whoever_reads_the_process(
    client, actors, process, user_factory
):
    owner = actors[0]
    performer = performer_in(process, user_factory)
    review = ("userTask", "UT-0602", {"govtic__performer": f"user:{performer.pk}", "name": "Review"})
    adopt(actors, process, flow_of(review))
    instance = begin(owner, process, business_key="CASE-7")
    task = Task.objects.get(source_type=engine.SOURCE)
    instance_url = reverse("management:process-instance-detail", args=[instance.pk])
    task_url = reverse("management:task-detail", args=[task.pk])
    origin = "Process Case handling · step BPM.UT-0602 · CASE-7"

    client.force_login(owner)
    page = client.get(task_url)
    assert page.context["provenance"]["label"] == origin
    assert page.context["provenance"]["url"] == instance_url
    assert page.context["provenance"]["instance_title"] == "CASE-7"
    assert f'href="{instance_url}' in page.text and "Open instance" in page.text
    # The performer reads only their task: its origin is named, but nothing links to the instance page,
    # which would answer 404.
    client.force_login(performer)
    page = client.get(task_url)
    assert page.context["provenance"]["label"] == origin
    assert page.context["provenance"]["url"] == ""
    assert page.context["provenance"]["process_url"] == ""
    assert "BPM.UT-0602" in page.text and instance_url not in page.text and "Open instance" not in page.text
    assert client.get(instance_url).status_code == 404


def test_a_process_task_and_its_case_are_for_its_performer_and_the_operators_not_for_a_reader(
    client, actors, process, user_factory
):
    owner, manager = actors
    performer = performer_in(process, user_factory)
    review = ("userTask", "UT-0802", {"govtic__performer": f"user:{performer.pk}", "name": "Review"})
    adopt(actors, process, record_event("work.task", "created", then=(review,)))
    new_task(owner, title="Laptops")
    run_jobs()
    instance = process.instances.get()
    task = Task.objects.get(source_type=engine.SOURCE)
    assert task.title == "Review · Laptops"  # the record's label: case data
    instance_url = reverse("management:process-instance-detail", args=[instance.pk])
    task_url = reverse("management:task-detail", args=[task.pk])

    def sees(user, tab):
        """Whether ``user`` finds the task in their task list and opens it."""
        client.force_login(user)
        listed = task.title in client.get(reverse("management:task-list"), {"tab": tab}).content.decode()
        return listed, client.get(task_url).status_code

    # A reader of the process who follows the task (after commenting on it, say) no longer sees it, nor its
    # case on the instance page: the current step only.
    reader = user_factory(role=Role.VIEWER, unit=process.unit)
    TaskFollower.objects.create(task=task, user=reader)
    assert sees(reader, "following") == (False, 403)
    page = client.get(instance_url).content.decode()
    assert "BPM.UT-0802" in page and "Laptops" not in page and task_url not in page
    for operator in (owner, manager):  # the process owner, and whoever executes processes in its unit
        assert sees(operator, "managed") == (True, 200)
        page = client.get(instance_url).content.decode()
        assert f"{task.title}</a>" in page and task_url in page
    assert sees(performer, "mine") == (True, 200)


def gated():
    """GX-0603 takes a path only for an amount over 10 or below 0, and has no default path."""
    return definitions(
        element("startEvent", "SE-0601")
        + element("exclusiveGateway", "GX-0603", name="Amount check")
        + element("endEvent", "EE-0698")
        + element("endEvent", "EE-0699")
        + flow("SF-06010603", "SE-0601", "GX-0603")
        + flow("SF-06030699", "GX-0603", "EE-0699", "amount &gt; 10")
        + flow("SF-06030698", "GX-0603", "EE-0698", "amount &lt; 0")
    )


def editor_config(page):
    return json.loads(page.split('id="bpm-config" type="application/json">', 1)[1].split("</script>", 1)[0])


def test_the_diagram_marks_open_incidents_and_the_flows_taken_and_a_hint_says_what_to_do(
    client, actors, process, user_factory
):
    owner = actors[0]
    adopt(actors, process, gated())
    instance = begin(owner, process, variables={"amount": 5})
    assert instance.incidents.get().kind == "NO_PATH"
    url = reverse("management:process-instance-detail", args=[instance.pk])
    hint = escape(
        "No path's condition held and there is no default path: correct the data and Retry, "
        "or Resolve to end this path."
    )
    legend = [
        f'<span class="bpm-legend-key bpm-legend-{kind}" aria-hidden="true"></span>{label}</li>'
        for kind, label in (("active", "Active"), ("done", "Done"), ("incident", "Incident"))
    ]
    # The hint is a plain sentence about the kind of incident, without case data: whoever reads it sees it.
    for user in (owner, user_factory(role=Role.VIEWER, unit=process.unit)):
        client.force_login(user)
        page = client.get(url).content.decode()
        config = editor_config(page)
        assert (config["overlays"], config["done"], config["incidents"]) == (
            {"GX-0603": 1},
            ["SE-0601", "SF-06010603"],  # the elements and the flows the instance passed
            ["GX-0603"],
        )
        assert hint in page and all(key in page for key in legend)
    engine.resolve(owner, instance.incidents.get(), note="Settled by phone")
    run_jobs()
    page = client.get(url).content.decode()
    assert editor_config(page)["incidents"] == [] and hint not in page  # nothing is left to do


def test_operators_read_each_variable_whole_and_in_words_and_the_key_a_message_wait_expects(
    client, actors, process, user_factory
):
    owner = actors[0]
    paid = element(
        "intermediateCatchEvent",
        "IC-0603",
        '<bpmn:messageEventDefinition id="MED_0603" messageRef="MSG-0001" />',
        govtic__correlation="order",
    )
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0601"), paid, ("endEvent", "EE-0699")),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        ),
    )
    instance = begin(owner, process, variables={"order": "ORDER-5521"})
    note = "First line\nSecond line " + "x" * 300
    items, supplier = ["laptop", "dock"], {"name": "ACME", "rating": 4}
    m.ProcessInstance.objects.filter(pk=instance.pk).update(
        variables={
            "order": "ORDER-5521",
            "note": note,
            "approved": True,
            "rejected": False,
            "missing": None,
            "amount": 1200.5,
            "items": items,
            "supplier": supplier,
        }
    )
    url = reverse("management:process-instance-detail", args=[instance.pk])
    wait = 'Message · <span class="record-code" translate="no">BPM.IC-0603</span> · paid'

    client.force_login(owner)
    page = client.get(url).content.decode()

    def cell(name, value):
        return (
            f'<td data-label="Name"><code>{name}</code></td>'
            f'<td class="whitespace-pre-wrap break-words" data-label="Value">{value}</td>'
        ) in page

    assert cell("note", note) and cell("approved", "Yes") and cell("rejected", "No")  # whole, never cut
    assert cell("missing", "—") and cell("amount", "1200.5") and cell("order", "ORDER-5521")
    for name, summary, value in (("items", "List", items), ("supplier", "Record", supplier)):
        assert (
            f'<td data-label="Name"><code>{name}</code></td><td data-label="Value"><details><summary>{summary}</summary>'
            f'<pre class="payload-preview compact-json">{escape(json.dumps(value, indent=2))}</pre></details></td>'
        ) in page
    assert f'<li class="py-2">{wait} · Correlation: ORDER-5521</li>' in page
    with translation.override("pt-br"):  # numbers and words as the reader writes them
        assert _variables({"amount": 1200.5, "approved": True, "items": []}) == [
            ("amount", "1200,5", ""),
            ("approved", "Sim", ""),
            ("items", [], "Lista"),
        ]

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    page = client.get(url).content.decode()
    assert f'<li class="py-2">{wait}</li>' in page and "ORDER-5521" not in page


def test_operators_correct_a_variable_of_an_instance_held_by_an_incident_and_retry(
    client, actors, process, user_factory, other_unit
):
    owner = actors[0]
    adopt(actors, process, gated())
    instance = begin(owner, process, variables={"amount": 5})
    incident = instance.incidents.get()
    page_url = reverse("management:process-instance-detail", args=[instance.pk])
    correct_url = reverse("management:process-instance-correct", args=[instance.pk])

    def correct(name, value, reason="Typed wrong in the request"):
        data = {"name": name, "value": value, "reason": reason}
        return client.post(correct_url, data, HTTP_REFERER=page_url, follow=True).content.decode()

    # Not for a reader of the process, and not found by anyone outside it.
    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert correct_url not in client.get(page_url).content.decode()
    assert "Only the process owner or its managers can operate its instances." in correct("amount", "=20")
    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    assert client.post(correct_url, {"name": "amount", "value": "=20", "reason": "No"}).status_code == 404

    client.force_login(owner)
    assert correct_url in client.get(page_url).content.decode()  # next to Retry, while the incident is open
    assert "These variable names are reserved by the platform: record." in correct("record", "x")
    assert "A variable name has only letters, digits and underscores" in correct("total amount", "=20")
    assert "Please state a justification." in correct("amount", "=20", reason=" ")
    instance.refresh_from_db()
    assert instance.variables == {"amount": 5}

    # A value as a modeler writes one, over the case data: text as written, = to compute.
    correct("checked", "Confirmed by phone CHECK-7731")
    correct("amount", "=amount * 4")
    instance.refresh_from_db()
    assert instance.variables == {"amount": 20, "checked": "Confirmed by phone CHECK-7731"}
    corrections = AuditEvent.objects.filter(action="WORKFLOW_BPMS_VARIABLE_CORRECTED").order_by("pk")
    assert [(event.object_id, event.actor, event.metadata) for event in corrections] == [
        (str(instance.pk), owner, {"variable": name, "reason": "Typed wrong in the request"})
        for name in ("checked", "amount")
    ]
    trail = json.dumps([[event.before, event.after, event.metadata] for event in AuditEvent.objects.all()])
    assert "CHECK-7731" not in trail  # the value reaches the trail only as the variables' digest

    client.post(reverse("management:process-incident-retry", args=[incident.pk]))
    run_jobs()
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0699")
    assert correct_url not in client.get(page_url).content.decode()
    assert "Variables can be corrected only while an open incident can be retried." in correct("amount", "=1")


def test_the_correction_is_offered_once_and_only_while_an_open_incident_can_be_retried(
    client, actors, process
):
    owner = actors[0]
    another(process, "TGT")  # takes no message: the send is refused once its path has gone on to the task
    paths = (  # two gateways with no path for an amount of 5, and a send, then a task, after the fork
        ("SF-0612", "SE-0601", "GP-0602", None),
        ("SF-0613", "GP-0602", "GX-0603", None),
        ("SF-0614", "GP-0602", "GX-0606", None),
        ("SF-0615", "GP-0602", "SD-0609", None),
        ("SF-0616", "GX-0603", "EE-0604", "amount &gt; 10"),
        ("SF-0617", "GX-0603", "EE-0605", "amount &lt; 0"),
        ("SF-0618", "GX-0606", "EE-0607", "amount &gt; 10"),
        ("SF-0619", "GX-0606", "EE-0608", "amount &lt; 0"),
        ("SF-0620", "SD-0609", "UT-0610", None),
        ("SF-0621", "UT-0610", "EE-0611", None),
    )
    adopt(
        actors,
        process,
        definitions(
            element("startEvent", "SE-0601")
            + element("parallelGateway", "GP-0602")
            + element("exclusiveGateway", "GX-0603")
            + element("exclusiveGateway", "GX-0606")
            + element("sendTask", "SD-0609", messageRef="MSG-0001", govtic__targetProcess="TGT")
            + element("userTask", "UT-0610", govtic__performer="owner", name="Review")
            + "".join(element("endEvent", ident) for ident in ("EE-0604", "EE-0605", "EE-0607", "EE-0608"))
            + element("endEvent", "EE-0611")
            + "".join(flow(*path) for path in paths),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        ),
    )
    instance = begin(owner, process, variables={"amount": 5})
    incidents = {incident.element_id: incident for incident in instance.incidents.all()}
    assert {element_id: incident.kind for element_id, incident in incidents.items()} == {
        "GX-0603": "NO_PATH",
        "GX-0606": "NO_PATH",
        "SD-0609": "SERVICE",
    }
    page_url = reverse("management:process-instance-detail", args=[instance.pk])
    correct_url = reverse("management:process-instance-correct", args=[instance.pk])

    def retry_offered(*element_ids):
        page = client.get(page_url).content.decode()
        return [
            reverse("management:process-incident-retry", args=[incidents[element_id].pk]) in page
            for element_id in element_ids
        ]

    client.force_login(owner)
    # Once on the page, not once per incident, and Retry only where it runs the step again: the refused send
    # is no longer held by its step, which went on.
    assert client.get(page_url).content.decode().count(correct_url) == 1
    assert retry_offered("GX-0603", "GX-0606", "SD-0609") == [True, True, False]
    for element_id in ("GX-0603", "GX-0606"):
        engine.resolve(owner, incidents[element_id], note="Settled by phone")
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "RUNNING" and instance.incidents.filter(state="OPEN").count() == 1
    assert correct_url not in client.get(page_url).content.decode()  # that incident can only be resolved
    data = {"name": "amount", "value": "=20", "reason": "Typed wrong"}
    refused = client.post(correct_url, data, HTTP_REFERER=page_url, follow=True).content.decode()
    assert "Variables can be corrected only while an open incident can be retried." in refused
    instance.refresh_from_db()
    assert instance.variables == {"amount": 5}


def test_an_operator_who_cannot_open_a_current_task_reads_its_title_without_a_link(
    client, actors, process, user_factory
):
    owner = actors[0]
    adopt(actors, process, flow_of(REVIEW))
    instance = begin(owner, process, business_key="CASE-7")
    task_url = reverse("management:task-detail", args=[Task.objects.get(source_type=engine.SOURCE).pk])
    # Someone who executes processes in the process unit and has no task rights there.
    operates = AccessRole.objects.create(code="PROCESS_OPERATOR", name="Operate processes")
    operates.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    operator = user_factory(role=None)
    RoleAssignment.objects.create(user=operator, role=operates, unit=process.unit)
    client.force_login(operator)
    assert client.get(task_url).status_code == 403  # no task rights in its unit
    page = client.get(reverse("management:process-instance-detail", args=[instance.pk])).content.decode()
    assert "<small>Review · CASE-7</small>" in page and task_url not in page
    assert editor_config(page)["links"] == {}


def test_start_form_offers_target_date_only_for_steps_and_distinguishes_default_pools(
    client, actors, process, user_factory
):
    from datetime import date

    from governance.services import bpm

    owner = actors[0]
    adopt(actors, process, gated())  # exclusive gateway: outside the steps profile
    client.force_login(owner)
    non_steps_form = client.get(reverse("management:process-instance-start", args=[process.pk])).context[
        "form"
    ]
    assert "target_date" not in non_steps_form.fields

    steps_process = another(process, "STP")
    role = AccessRole.objects.create(code="STEP_POOL", name="Step pool")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["management.tasks.read", "management.tasks.execute"])
    )
    from work.models import TaskPoolPolicy

    TaskPoolPolicy.objects.create(
        unit=steps_process.unit, required_role=role, self_claim_enabled=True, configured_by=owner
    )
    revision = bpm.steps_draft(owner, steps_process)
    revision = bpm.save_steps(
        owner,
        revision,
        steps=[
            {"code": "Step_1", "name": "Prepare", "performer": "binding:exec", "duration": 2},
            {
                "code": "Step_2",
                "name": "Review",
                "performer": "binding:rev",
                "predecessors": ["Step_1"],
                "duration": 1,
            },
        ],
        responsibilities=[
            {"key": "exec", "name": "Executor", "default": ""},
            {"key": "rev", "name": "Reviewer", "default": f"role:{role.id}"},
        ],
        version=revision.version,
    )
    bpm.publish(owner, revision, version=revision.version)
    start_form = client.get(reverse("management:process-instance-start", args=[steps_process.pk])).context[
        "form"
    ]
    assert "target_date" in start_form.fields
    assert start_form.fields["responsibility_exec"].choices[0] == ("", "—")
    assert start_form.fields["responsibility_rev"].choices[0] == ("", "Use default pool")

    instance = engine.start(
        owner,
        steps_process,
        business_key="STEP-SECRET",
        responsibilities={"exec": f"user:{owner.pk}"},
        target_date=date(2027, 5, 20),
    )
    detail_url = reverse("management:process-instance-detail", args=[instance.pk])
    assert "Target date:" in client.get(detail_url).content.decode()
    client.force_login(user_factory(role=Role.VIEWER, unit=steps_process.unit))
    viewer_page = client.get(detail_url).content.decode()
    assert "Target date:" not in viewer_page and "2027-05-20" not in viewer_page
    assert "STEP-SECRET" not in viewer_page
