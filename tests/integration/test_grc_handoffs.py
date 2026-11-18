"""Second-line decisions and unowned findings reach someone who can act on them and stay in the trail."""

from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import AssessmentState, ComplianceProgram, ControlAssessment
from compliance.services.diligences import (
    close_diligence,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    reassign_diligence,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import create_action_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    reassign_finding,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.workflow import request_exception, schedule_compliance_work
from core.models import AuditEvent, Notification, Role
from governance.services.audit_presentation import object_names, record_url
from governance.services.grc_work import close_stale
from tests.support import compliance as compliance_cases
from tests.support.compliance import _passive_pdf_bytes, evidence_file
from tests.support.compliance_campaigns import running_campaign
from tests.support.frontend import has_control
from tests.support.grc_integration import local_baseline as _fixture_local_baseline
from work.models import TERMINAL_TASK_STATUSES, Task, TaskStatus

catalog_factory = compliance_cases.catalog_factory
local_baseline = _fixture_local_baseline

pytestmark = pytest.mark.django_db


def _decision_link():
    return reverse("compliance:awaiting-decision-list") + "?scope_content=local"


@pytest.fixture
def audit(user_factory, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    from django.core.files.uploadedfile import SimpleUploadedFile

    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="HO", name="Hand-offs")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-HO",
        title="Audit",
        audit_firm="Audit Ltd.",
        scope="Controls",
        starts_on=timezone.localdate() - timedelta(days=3),
    )
    today = timezone.localdate()
    report = create_external_audit_report(
        engagement=engagement,
        actor=second_line,
        reference="RAI-HO",
        title="Report",
        issued_on=today - timedelta(days=2),
        received_on=today - timedelta(days=2),
        response_due_date=today + timedelta(days=10),
        upload=SimpleUploadedFile("r.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-HO",
        title="Hand-off finding",
        description="Description",
        severity="HIGH",
        owner=owner,
        response_due_date=today + timedelta(days=7),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=second_line,
        reference="DIL-HO",
        title="Request",
        request_text="Request text",
        received_on=today,
        response_due_date=today + timedelta(days=5),
        owner=owner,
    )
    return {
        "report": report,
        "finding": finding,
        "diligence": diligence,
        "owner": owner,
        "second_line": second_line,
    }


def _open(task) -> bool:
    task.refresh_from_db()
    return task.status not in TERMINAL_TASK_STATUSES


def _submit_finding_response(audit):
    item = submit_finding_response(audit["finding"], audit["owner"], response_text="Answer")
    return item, audit["finding"].response_due_date, f"compliance-finding-response-review:{item.pk}"


def _submit_diligence_response(audit):
    item = submit_diligence_response(audit["diligence"], audit["owner"], response_text="Answer")
    return item, audit["diligence"].response_due_date, f"external-audit-diligence-review:{item.pk}"


def _request_finding_extension(audit):
    finding = audit["finding"]
    item = request_deadline_extension(
        finding,
        audit["owner"],
        kind="RESPONSE",
        requested_due_date=finding.response_due_date + timedelta(days=5),
        justification="More evidence",
    )
    return item, finding.response_due_date, f"compliance-finding-extension:{item.pk}"


def _request_diligence_extension(audit):
    diligence = audit["diligence"]
    item = request_diligence_extension(
        diligence,
        audit["owner"],
        requested_due_date=diligence.response_due_date + timedelta(days=5),
        justification="More evidence",
    )
    return item, diligence.response_due_date, f"external-audit-diligence-extension:{item.pk}"


@pytest.mark.parametrize(
    ("open_item", "decide", "record", "anchor"),
    [
        (_submit_finding_response, review_finding_response, "finding", "finding-response"),
        (_submit_diligence_response, review_diligence_response, "diligence", "diligence-response"),
        (_request_finding_extension, decide_deadline_extension, "finding", "finding-extensions"),
        (_request_diligence_extension, decide_diligence_extension, "diligence", "diligence-extensions"),
    ],
)
def test_second_line_decision_opens_a_review_pool_task_closed_by_the_decision(
    client, audit, user_factory, open_item, decide, record, anchor
):
    second_line = audit["second_line"]
    other_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    item, due_date, notification_key = open_item(audit)

    task = Task.objects.get(source_key=f"{item._meta.label_lower}:{item.pk}:grc-pending")
    assert task.assignee_id is None
    assert task.required_capability_id == "compliance.programs.review"
    assert task.kind == "REVIEW" and task.due_date == due_date and _open(task)
    notification = Notification.objects.get(dedup_key=f"{notification_key}:{second_line.pk}")
    # The link lands on the record, at the section holding the decision.
    route = (
        "compliance:finding-detail" if record == "finding" else "compliance:external-audit-diligence-detail"
    )
    page = reverse(route, args=[audit[record].pk])
    assert notification.link == f"{page}#{anchor}"
    client.force_login(second_line)
    assert f'id="{anchor}"' in client.get(notification.link).text

    decide(item, second_line, approve=False, notes="Not enough.")
    assert not _open(task)
    # Deciding settles the request for every reviewer it was sent to, not only the decider.
    assert not Notification.objects.filter(
        dedup_key__startswith=f"{notification_key}:", read_at=None
    ).exists()
    assert Notification.objects.get(dedup_key=f"{notification_key}:{other_reviewer.pk}").read_at


@pytest.mark.parametrize(
    ("request_extension", "decide", "record"),
    [
        (_request_finding_extension, decide_deadline_extension, "finding"),
        (_request_diligence_extension, decide_diligence_extension, "diligence"),
    ],
)
def test_an_extension_request_overtaken_by_a_new_deadline_can_still_be_rejected(
    audit, request_extension, decide, record
):
    second_line, source = audit["second_line"], audit[record]
    extension, due_date, _ = request_extension(audit)
    task = Task.objects.get(source_key=f"{extension._meta.label_lower}:{extension.pk}:grc-pending")
    # The coordination moves the deadline while the request waits for the second line.
    type(source).objects.filter(pk=source.pk).update(response_due_date=due_date + timedelta(days=2))

    with pytest.raises(ValidationError):
        decide(extension, second_line, approve=True)
    decide(extension, second_line, approve=False, notes="Overtaken by the new deadline.")
    # The rejection clears the decision queue and frees the slot for a new request.
    assert not _open(task)
    source.refresh_from_db()
    assert request_extension(audit)[0].status == "REQUESTED"


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_finding_and_diligence_decisions_lock_the_task_graph_before_the_audit_trail(audit):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    second_line, owner, diligence = audit["second_line"], audit["owner"], audit["diligence"]
    finding = audit["finding"]
    # Each of these writes audited rows and syncs a task: transition_task takes graph, then audit.
    # Writers of the same finding, action or diligence rows take the graph first as well, or a
    # decision (graph, then rows) and an edit of that record (rows, then graph) deadlock.
    with (
        graph_before_audit(),
        advisory_lock_before_rows("compliance_compliancefinding", GRAPH_LOCK),
        advisory_lock_before_rows("compliance_findingaction", GRAPH_LOCK),
        advisory_lock_before_rows("compliance_externalauditdiligence", GRAPH_LOCK),
    ):
        response = submit_finding_response(finding, owner, response_text="Answer")
        review_finding_response(response, second_line, approve=False, notes="Not enough.")
        extension = _request_finding_extension(audit)[0]
        decide_deadline_extension(extension, second_line, approve=False, notes="Not now.")
        action = create_finding_action(
            finding=finding,
            actor=owner,
            title="Fix",
            description="Fix the control",
            owner=owner,
            due_date=timezone.localdate() + timedelta(days=10),
        )
        transition_finding_action(action, owner, "IN_PROGRESS")
        reassign_finding(finding, second_line, owner, reason="Confirmed owner.")
        create_diligence_artifact(
            diligence=diligence, actor=owner, direction="RESPONSE", title="Log", url="https://example.org/log"
        )
        reassign_diligence(diligence, second_line, owner, reason="Confirmed owner.")
        extension = _request_diligence_extension(audit)[0]
        decide_diligence_extension(extension, second_line, approve=False, notes="Not now.")
        response = submit_diligence_response(diligence, owner, response_text="Answer")
        review_diligence_response(response, second_line, approve=True)
        send_diligence_response(response, second_line, delivery_reference="P-1")
        close_diligence(diligence, second_line, notes="Delivery confirmed.")


def test_diligence_owner_task_waits_while_the_second_line_reviews(client, audit):
    diligence, owner = audit["diligence"], audit["owner"]
    task = Task.objects.get(source_type="compliance", source_object_id=str(diligence.pk), assignee=owner)
    assert _open(task)

    response = submit_diligence_response(diligence, owner, response_text="Answer")
    assert not _open(task)
    # The diligence page says why the owner's task shows as done while the response is reviewed.
    client.force_login(owner)
    page = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert "the owner's task is closed and reopens if the response is returned" in html.unescape(page.text)

    review_diligence_response(response, audit["second_line"], approve=False, notes="Add evidence.")
    assert _open(task)


def test_awaiting_my_decision_lists_what_the_user_may_decide(client, audit, local_baseline):
    manager, _, program_control = local_baseline
    owner, second_line = audit["owner"], audit["second_line"]
    _submit_finding_response(audit)
    _submit_diligence_response(audit)
    _request_finding_extension(audit)
    _request_diligence_extension(audit)
    request_exception(
        program_control,
        manager,
        justification="Temporary impossibility",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=30),
    )
    url = _decision_link()

    client.force_login(second_line)
    page = client.get(url)
    # The exception belongs to a unit program; the audit program is in the institutional context.
    assert page.context["total"] == 1
    assert program_control.control.code in page.content.decode()
    assert client.get(url + "&scope_content=institutional").context["total"] == 4
    # Finding and diligence filters do not narrow decisions, so the summary does not claim them.
    assert client.get(url + "&type=external-diligence").context["applied_filters"] == [
        "open",
        "awaiting my decision",
    ]
    # Who prepared or requested the items cannot decide them.
    client.force_login(owner)
    assert client.get(url).context["total"] == 0
    assert client.get(url + "&scope_content=institutional").context["total"] == 0
    # The exception request notification leads to the request's card on its program.
    notification = Notification.objects.get(
        recipient=second_line, dedup_key__startswith="compliance-exception-requested:"
    )
    exception = program_control.exceptions.get()
    program_url = reverse("compliance:program-detail", args=[program_control.baseline.program_id])
    assert notification.link == f"{program_url}#exception-{exception.pk}"
    client.force_login(second_line)
    assert f'id="exception-{exception.pk}"' in client.get(notification.link).text


@pytest.mark.locale("en")
def test_requested_exception_comes_first_open_and_named_in_the_deciders_next_action(
    client, audit, local_baseline, user_factory
):
    from compliance.models import ControlException

    manager, _, program_control = local_baseline
    second_line, other_decider = audit["second_line"], user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    for status in ("APPROVED", "EXPIRED", "REJECTED"):
        ControlException.objects.create(
            program_control=program_control,
            justification=f"Old {status}",
            compensating_controls="None",
            valid_until=today - timedelta(days=1),
            status=status,
            requested_by=manager,
        )
    requested = request_exception(
        program_control,
        manager,
        justification="Temporary impossibility",
        compensating_controls="Manual review",
        valid_until=today + timedelta(days=30),
    )
    program_url = reverse("compliance:program-detail", args=[program_control.baseline.program_id])

    client.force_login(second_line)
    page = client.get(program_url)
    assert page.context["exceptions"][0] == requested
    text = page.text
    card = text[text.index(f'id="exception-{requested.pk}"') :]
    assert card[card.index("<details") :].split(">", 1)[0].endswith(" open")
    code = program_control.control.code
    assert re.search(rf'<a href="[^"]*#exception-{requested.pk}">Decide exception request: {code}</a>', text)
    # The queue row and the exceptions list open the card too.
    rows = client.get(_decision_link()).context["page"]
    assert [row["url"] for row in rows] == [f"{program_url}#exception-{requested.pk}"]
    assert f"#exception-{requested.pk}" in client.get(reverse("compliance:exception-list")).text
    # Who requested it is not offered the decision.
    client.force_login(manager)
    assert "Decide exception request" not in client.get(program_url).text

    from compliance.services.workflow import decide_exception

    decide_exception(requested, second_line, approve=False, notes="Not now.")
    assert Notification.objects.get(
        dedup_key=f"compliance-exception-requested:{requested.pk}:{other_decider.pk}"
    ).read_at


def test_awaiting_my_decision_gathers_reviews_owner_assignments_and_responses_to_send(
    client, audit, catalog_factory, user_factory, unit
):
    second_line, owner = audit["second_line"], audit["owner"]
    _, _, assessment = running_campaign(catalog_factory, user_factory, unit)
    ControlAssessment.objects.filter(pk=assessment.pk).update(state=AssessmentState.SUBMITTED)
    unowned = create_external_finding(
        report=audit["report"],
        actor=second_line,
        reference="ACH-NOBODY",
        title="Nobody owns this",
        description="Not triaged.",
    )
    finding_response = submit_finding_response(audit["finding"], owner, response_text="Answer")
    review_finding_response(finding_response, second_line, approve=True)
    diligence_response = submit_diligence_response(audit["diligence"], owner, response_text="Answer")
    review_diligence_response(diligence_response, second_line, approve=True)
    client.force_login(second_line)

    def listed(content):
        page = client.get(reverse("compliance:awaiting-decision-list"), {"scope_content": content})
        return {row["url"] for row in page.context["page"]}

    assert reverse("compliance:assessment-detail", args=[assessment.pk]) in listed("local")
    to_send = {
        reverse("compliance:finding-detail", args=[audit["finding"].pk]),
        reverse("compliance:external-audit-diligence-detail", args=[audit["diligence"].pk]),
    }
    assert listed("institutional") == {reverse("compliance:finding-detail", args=[unowned.pk]), *to_send}
    send_finding_response(finding_response, second_line, delivery_reference="P-1")
    send_diligence_response(diligence_response, second_line, delivery_reference="P-2")
    assert not listed("institutional") & to_send


def test_decision_list_sits_under_the_compliance_dashboard(client, audit):
    _submit_finding_response(audit)
    client.force_login(audit["second_line"])

    # Links stored before the list had its own page land on it, filters kept.
    old = client.get(reverse("compliance:tracking-list"), {"focus": "decision", "q": "HO"})
    assert old.status_code == 302
    page = client.get(old.url)
    assert page.request["PATH_INFO"] == reverse("compliance:awaiting-decision-list")
    assert page.context["query"] == "HO"
    crumbs = [str(crumb["label"]) for crumb in page.context["management_navigation"]["breadcrumbs"]]
    assert crumbs[-3:] == ["Compliance", "Overview", "Awaiting my decision"]


def test_task_page_points_to_the_decisions_waiting_in_closed_pools(client, audit):
    _submit_finding_response(audit)
    queue = reverse("compliance:awaiting-decision-list")
    client.force_login(audit["second_line"])

    mine = client.get(reverse("management:task-list")).text
    # The audit program is organizational: the link opens the whole list, which shows the decision.
    assert f'href="{queue}?scope_unit=all&amp;scope_content=all' in mine
    assert "Decisions waiting for you" in mine
    pools = client.get(reverse("management:task-list"), {"tab": "pools"})
    assert pools.context["closed_pool_count"] == 0
    client.force_login(audit["owner"])
    assert "Decisions waiting for you" not in client.get(reverse("management:task-list")).text


@pytest.mark.locale("en")
def test_task_page_lists_the_three_most_urgent_compliance_decisions(client, audit):
    _submit_finding_response(audit)
    _submit_diligence_response(audit)
    _request_finding_extension(audit)
    _request_diligence_extension(audit)
    client.force_login(audit["second_line"])

    page = client.get(reverse("management:task-list"))
    rows = page.context["urgent_decisions"]
    # Sorted as the decision list: the diligence (due in 5 days) before the finding (due in 7).
    assert [row["sort_date"] for row in rows] == [
        audit["diligence"].response_due_date,
        audit["diligence"].response_due_date,
        audit["finding"].response_due_date,
    ]
    for row in rows:
        assert row["reference"] in page.text and f'href="{row["url"]}' in page.text
    client.force_login(audit["owner"])
    assert not client.get(reverse("management:task-list")).context["urgent_decisions"]


@pytest.mark.locale("en")
def test_next_action_tells_the_reviewer_they_can_decide_and_links_the_decision(client, audit):
    diligence, owner = audit["diligence"], audit["owner"]
    _submit_diligence_response(audit)
    _request_diligence_extension(audit)
    page_url = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])

    client.force_login(audit["second_line"])
    text = client.get(page_url).text
    assert re.search(r'You can decide: <a href="[^"]*#diligence-response">Review the answer</a>', text)
    assert re.search(r'<a href="[^"]*#diligence-extensions">Deadline extension requested until', text)
    client.force_login(owner)
    assert "You can decide" not in client.get(page_url).text


@pytest.mark.locale("en")
def test_next_action_does_not_offer_dispatch_while_an_extension_waits(client, audit):
    item, *_ = _submit_diligence_response(audit)
    review_diligence_response(item, audit["second_line"], approve=True)
    _request_diligence_extension(audit)

    client.force_login(audit["second_line"])
    page = client.get(reverse("compliance:external-audit-diligence-detail", args=[audit["diligence"].pk]))
    # Sending the reply is refused until the extension is decided: the extension item leads there.
    assert not page.context["next_action"].get("viewer_decides")
    assert re.search(r'<a href="[^"]*#diligence-extensions">Deadline extension requested until', page.text)


@pytest.mark.locale("en")
def test_next_action_of_a_finding_without_owner_links_the_coordination_to_assign_one(client, audit):
    unowned = create_external_finding(
        report=audit["report"],
        actor=audit["second_line"],
        reference="ACH-NOBODY",
        title="Nobody owns this",
        description="Not triaged.",
    )
    client.force_login(audit["second_line"])
    text = client.get(reverse("compliance:finding-detail", args=[unowned.pk])).text
    edit = reverse("compliance:finding-edit", args=[unowned.pk])
    assert re.search(
        rf'You can decide: <a href="{edit}[^"]*">Assign a person responsible and deadlines</a>', text
    )


def test_task_pools_tab_does_not_count_decisions_pending_in_grc_pools(client, audit):
    _submit_finding_response(audit)
    client.force_login(audit["second_line"])

    assert Task.objects.filter(source_key__endswith=":grc-pending").exclude(status__in=TERMINAL_TASK_STATUSES)
    assert client.get(reverse("management:task-list") + "?tab=pools").context["closed_pool_count"] == 0


def test_finding_without_owner_gives_the_coordination_a_task_until_one_is_set(audit):
    finding = create_external_finding(
        report=audit["report"],
        actor=audit["second_line"],
        reference="ACH-NOBODY",
        title="Nobody owns this",
        description="Not triaged.",
    )
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:grc-pending")
    assert task.assignee_id is None and task.kind == "EXECUTE"
    assert task.required_capability_id == "compliance.findings.reassign"
    close_stale()
    assert _open(task)

    reassign_finding(finding, audit["second_line"], audit["owner"], reason="Triage done.")
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE


def test_finding_without_owner_reminds_the_reviewers_before_the_deadline(audit):
    finding = create_external_finding(
        report=audit["report"],
        actor=audit["second_line"],
        reference="ACH-REMIND",
        title="Nobody owns this",
        description="Not triaged.",
        response_due_date=timezone.localdate() + timedelta(days=3),
    )
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=audit["second_line"], dedup_key__startswith=f"compliance-finding-response:{finding.pk}:"
    ).exists()


def _trail(*records):
    """The named workflow events of the records, oldest first."""
    return [
        (event.action, event.object_id, event.metadata)
        for event in AuditEvent.objects.filter(
            object_id__in=[str(record.pk) for record in records], action__startswith="WORKFLOW_"
        ).order_by("id")
    ]


def test_diligence_decisions_are_recorded_with_their_notes(audit):
    diligence, owner, second_line = audit["diligence"], audit["owner"], audit["second_line"]
    document = create_diligence_artifact(
        diligence=diligence, actor=owner, direction="RESPONSE", title="Log", url="https://example.org/log"
    )
    extension = request_diligence_extension(
        diligence,
        owner,
        requested_due_date=diligence.response_due_date + timedelta(days=5),
        justification="More evidence",
    )
    decide_diligence_extension(extension, second_line, approve=False, notes="The date is fixed.")
    returned = submit_diligence_response(diligence, owner, response_text="Answer")
    review_diligence_response(returned, second_line, approve=False, notes="Attach the log.")
    approved = submit_diligence_response(diligence, owner, response_text="Answer with the log")
    review_diligence_response(approved, second_line, approve=True, notes="Sufficient.")
    send_diligence_response(approved, second_line, delivery_reference="Letter 12")
    close_diligence(diligence, second_line, notes="Receipt confirmed.")

    trail = _trail(diligence, returned, approved)
    record, first, second = str(diligence.pk), str(returned.pk), str(approved.pk)
    assert [(action, object_id) for action, object_id, _ in trail] == [
        ("WORKFLOW_ARTIFACT_UPLOAD", record),
        ("WORKFLOW_EXTENSION_REQUEST", record),
        ("WORKFLOW_EXTENSION_REJECT", record),
        ("WORKFLOW_SUBMIT", first),
        ("WORKFLOW_RETURN", first),
        ("WORKFLOW_SUBMIT", second),
        ("WORKFLOW_APPROVE", second),
        ("WORKFLOW_SEND", second),
        ("WORKFLOW_CLOSE", record),
    ]
    metadata = [item for _, _, item in trail]
    assert metadata[0]["document"] == str(document.pk)
    assert metadata[1]["justification"] == "More evidence"
    assert metadata[2]["notes"] == "The date is fixed."
    assert metadata[4]["notes"] == "Attach the log."
    assert metadata[6]["notes"] == "Sufficient."
    assert metadata[7]["delivery_reference"] == "Letter 12"
    assert metadata[8]["notes"] == "Receipt confirmed."
    upload = AuditEvent.objects.get(object_id=str(document.pk), action="CREATE")
    assert object_names([upload]) == {(upload.object_type, str(document.pk)): "Log"}
    assert record_url(upload) == reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])


def test_finding_response_and_action_decisions_are_recorded_with_their_notes(audit):
    finding, owner, second_line = audit["finding"], audit["owner"], audit["second_line"]
    action = create_finding_action(
        finding=finding,
        actor=second_line,
        title="Fix the review",
        description="Run the review.",
        owner=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    transition_finding_action(action, owner, "IN_PROGRESS")
    create_action_evidence(
        actor=owner, action=action, title="Review log", upload=evidence_file("https://example.org/review")
    )
    transition_finding_action(action, owner, "COMPLETED", completion_notes="Review done.")
    extension = request_deadline_extension(
        finding,
        owner,
        kind="RESPONSE",
        requested_due_date=finding.response_due_date + timedelta(days=5),
        justification="More evidence",
    )
    decide_deadline_extension(extension, second_line, approve=True, notes="Granted once.")
    returned = submit_finding_response(finding, owner, response_text="Answer")
    review_finding_response(returned, second_line, approve=False, notes="Cite the action.")
    approved = submit_finding_response(finding, owner, response_text="Answer citing the action")
    review_finding_response(approved, second_line, approve=True, notes="Clear.")
    send_finding_response(approved, second_line, delivery_reference="Letter 13")

    trail = _trail(finding, action, returned, approved)
    record, task, first, second = (str(item.pk) for item in (finding, action, returned, approved))
    assert [(name, object_id) for name, object_id, _ in trail] == [
        ("WORKFLOW_ACTION_IN_PROGRESS", task),
        ("WORKFLOW_ACTION_COMPLETED", task),
        ("WORKFLOW_EXTENSION_REQUEST", record),
        ("WORKFLOW_EXTENSION_APPROVE", record),
        ("WORKFLOW_SUBMIT", first),
        ("WORKFLOW_RETURN", first),
        ("WORKFLOW_SUBMIT", second),
        ("WORKFLOW_APPROVE", second),
        ("WORKFLOW_SEND", second),
    ]
    metadata = [item for _, _, item in trail]
    assert metadata[1]["notes"] == "Review done."
    assert metadata[3]["notes"] == "Granted once."
    assert metadata[5]["notes"] == "Cite the action."
    assert metadata[7]["notes"] == "Clear."
    assert metadata[8]["delivery_reference"] == "Letter 13"
    # The trail names the response and the action and opens the finding from their events.
    sent = AuditEvent.objects.get(object_id=second, action="WORKFLOW_SEND")
    done = AuditEvent.objects.get(object_id=task, action="WORKFLOW_ACTION_COMPLETED")
    assert object_names([sent, done]) == {
        (sent.object_type, second): f"{finding} · v2",
        (done.object_type, task): "Fix the review",
    }
    assert {record_url(sent), record_url(done)} == {reverse("compliance:finding-detail", args=[finding.pk])}


def test_finding_page_links_auditors_to_its_history_with_its_responses(client, audit, user_factory):
    finding = audit["finding"]
    response = submit_finding_response(finding, audit["owner"], response_text="Answer")
    client.force_login(user_factory(role=Role.AUDITOR))

    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.status_code == 200
    assert f"?object={finding.pk}&amp;object={response.pk}" in page.content.decode()


@pytest.mark.locale("en")
def test_tracking_list_names_the_diligence_step_awaiting_dispatch(client, audit):
    review_diligence_response(
        submit_diligence_response(audit["diligence"], audit["owner"], response_text="Answer"),
        audit["second_line"],
        approve=True,
    )
    client.force_login(audit["second_line"])
    rows = client.get(reverse("compliance:tracking-list"), {"scope_content": "institutional"}).context["page"]
    url = reverse("compliance:external-audit-diligence-detail", args=[audit["diligence"].pk])
    (row,) = [row for row in rows if row["url"] == url]
    assert row["status"] == "Register the external submission of the approved response"


@pytest.mark.locale("en")
def test_extension_decision_row_says_which_deadline_is_extended(client, audit):
    _request_finding_extension(audit)
    client.force_login(audit["second_line"])
    page = client.get(reverse("compliance:awaiting-decision-list"), {"scope_content": "institutional"})
    (row,) = [row for row in page.context["page"] if "xtension" in str(row["type"])]
    assert row["status"] == "Requested · Reply deadline"


@pytest.mark.locale("en")
def test_reviewer_without_finding_edit_links_only_the_decision_and_waits_for_the_owner(
    client, audit, user_factory
):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment

    _submit_finding_response(audit)
    reviewer = user_factory(role=Role.VIEWER)
    role = AccessRole.objects.create(code="TEST_REVIEWER", name="Reviewer")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW),
                "compliance.findings.read",
            }
        )
    )
    RoleAssignment.objects.create(user=reviewer, role=role)
    client.force_login(reviewer)
    page = client.get(reverse("compliance:finding-detail", args=[audit["finding"].pk]))
    assert page.status_code == 200
    assert not page.context["can_edit"] and page.context["next_action"]["can_act"] is False
    from core.forms import person_label

    assert f"Waiting for {person_label(audit['owner'])}" in page.text
    assert re.search(r'<a href="[^"]*#finding-response">A response awaits review</a>', page.text)


def test_finding_response_page_names_the_preparer_and_labels_the_first_version(client, audit):
    from core.forms import person_label

    finding, owner = audit["finding"], audit["owner"]
    client.force_login(owner)
    url = reverse("compliance:finding-detail", args=[finding.pk])
    first = html.unescape(client.get(url).content.decode())
    assert has_control(first, "Submit to second-line review", tag="button")
    assert not has_control(first, "Submit new response revision", tag="button")

    submit_finding_response(finding, owner, response_text="Answer")
    page = html.unescape(client.get(url).content.decode())
    assert re.search(rf"Prepared by {re.escape(person_label(owner))} on ", page)
    assert " ed " not in page


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_deleting_finding_action_evidence_locks_the_task_graph_first(audit):
    from compliance.services.evidence import delete_evidence
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    finding, owner = audit["finding"], audit["owner"]
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Fix",
        description="Fix the control",
        owner=owner,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    transition_finding_action(action, owner, "IN_PROGRESS")
    evidence = create_action_evidence(
        actor=owner, action=action, title="Log", upload=evidence_file("https://example.org/l")
    )
    with (
        advisory_lock_before_rows("compliance_evidenceartifact", GRAPH_LOCK),
        advisory_lock_before_rows("compliance_findingaction", GRAPH_LOCK),
        graph_before_audit(),
    ):
        delete_evidence(actor=owner, evidence=evidence)


def test_archiving_the_program_closes_the_assign_an_owner_task(audit):
    finding = create_external_finding(
        report=audit["report"], actor=audit["second_line"], reference="ACH-ARCH", title="T", description="D"
    )
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:grc-pending")
    close_stale()
    assert _open(task)

    ComplianceProgram.objects.filter(pk=finding.program_id).update(archived_at=timezone.now())
    close_stale()
    task.refresh_from_db()
    assert not _open(task)


def test_changing_the_due_date_of_an_unowned_finding_updates_its_task(audit):
    from compliance.services.findings import announce_finding_owner

    finding = create_external_finding(
        report=audit["report"], actor=audit["second_line"], reference="ACH-DUE", title="T", description="D"
    )
    finding.response_due_date = timezone.localdate() + timedelta(days=30)
    finding.save(update_fields=["response_due_date", "updated_at"])
    announce_finding_owner(finding, audit["second_line"], None, reason="Deadlines updated.")
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:grc-pending")
    assert task.due_date == finding.response_due_date


def test_diligence_evidence_list_names_who_registered_it_and_when(client, audit):
    from core.forms import person_label

    owner = audit["owner"]
    create_diligence_artifact(
        diligence=audit["diligence"],
        actor=owner,
        direction="RESPONSE",
        title="Log",
        url="https://example.org/log",
    )
    client.force_login(audit["second_line"])
    page = client.get(
        reverse("compliance:external-audit-diligence-detail", args=[audit["diligence"].pk])
    ).text
    assert f"Registered by {person_label(owner)} on " in html.unescape(page)
    assert " ed " not in html.unescape(page)


@pytest.mark.locale("en")
def test_first_response_says_it_was_submitted_and_later_ones_say_new_version(audit, client):
    owner, second_line = audit["owner"], audit["second_line"]
    url = reverse("compliance:finding-response-submit", args=[audit["finding"].pk])
    client.force_login(owner)

    first = client.post(url, {"response_text": "First answer"}, follow=True)
    assert [str(m) for m in first.context["messages"]] == ["Response submitted to the 2nd line."]

    review_finding_response(audit["finding"].responses.get(), second_line, approve=False, notes="Not enough.")
    again = client.post(url, {"response_text": "Better answer"}, follow=True)
    assert [str(m) for m in again.context["messages"]] == [
        "New version of the response submitted to the 2nd line."
    ]
