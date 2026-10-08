"""Second-line decisions and unowned findings reach someone who can act on them."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram
from compliance.services.diligences import (
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    submit_diligence_response,
)
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    decide_deadline_extension,
    reassign_finding,
    request_deadline_extension,
    review_finding_response,
    submit_finding_response,
)
from compliance.services.workflow import request_exception, schedule_compliance_work
from core.models import Notification, Role
from governance.services.grc_work import close_stale
from tests.support import compliance as compliance_cases
from tests.support.compliance import _passive_pdf_bytes
from tests.support.grc_integration import local_baseline as _fixture_local_baseline
from work.models import TERMINAL_TASK_STATUSES, Task, TaskPoolPolicy, TaskStatus

catalog_factory = compliance_cases.catalog_factory
local_baseline = _fixture_local_baseline

pytestmark = pytest.mark.django_db


def _decision_link():
    return reverse("compliance:tracking-list") + "?focus=decision"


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
    ("open_item", "decide"),
    [
        (_submit_finding_response, review_finding_response),
        (_submit_diligence_response, review_diligence_response),
        (_request_finding_extension, decide_deadline_extension),
        (_request_diligence_extension, decide_diligence_extension),
    ],
)
def test_second_line_decision_opens_a_review_pool_task_closed_by_the_decision(
    client, audit, open_item, decide
):
    second_line = audit["second_line"]
    item, due_date, notification_key = open_item(audit)

    task = Task.objects.get(source_key=f"{item._meta.label_lower}:{item.pk}:grc-pending")
    assert task.assignee_id is None
    assert task.required_capability_id == "compliance.programs.review"
    assert task.kind == "REVIEW" and task.due_date == due_date and _open(task)
    notification = Notification.objects.get(dedup_key=f"{notification_key}:{second_line.pk}")
    # The link lands on the decision list showing the item, whatever unit scope was remembered.
    client.force_login(second_line)
    assert client.get(notification.link).context["total"] == 1

    decide(item, second_line, approve=False, notes="Not enough.")
    assert not _open(task)


def test_diligence_owner_task_waits_while_the_second_line_reviews(audit):
    diligence, owner = audit["diligence"], audit["owner"]
    task = Task.objects.get(source_type="compliance", source_object_id=str(diligence.pk), assignee=owner)
    assert _open(task)

    response = submit_diligence_response(diligence, owner, response_text="Answer")
    assert not _open(task)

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
    # The exception request notification leads to the same list, showing the request.
    notification = Notification.objects.get(
        recipient=second_line, dedup_key__startswith="compliance-exception-requested:"
    )
    client.force_login(second_line)
    assert program_control.control.code in client.get(notification.link).content.decode()


def test_task_pools_tab_counts_waiting_tasks_of_closed_pools(client, audit):
    _submit_finding_response(audit)
    second_line = audit["second_line"]
    url = reverse("management:task-list") + "?tab=pools"
    client.force_login(second_line)

    assert client.get(url).context["closed_pool_count"] == 1
    task = Task.objects.get(source_key__endswith=":grc-pending", source_type="compliance.findingresponse")
    TaskPoolPolicy.objects.create(
        required_capability_id=task.required_capability_id, self_claim_enabled=True, configured_by=second_line
    )
    assert client.get(url).context["closed_pool_count"] == 0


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
