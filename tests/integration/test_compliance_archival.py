"""Archive is an operational boundary, never a fabricated business conclusion."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from compliance.lifecycle import ProgramArchived, reconcile_archived_programs
from compliance.models import (
    ComplianceProgram,
    ComplianceReport,
    ProgramStatus,
    ReportStatus,
)
from compliance.services.diligences import (
    close_external_audit_engagement,
    create_external_audit_diligence,
    create_external_audit_engagement,
    submit_diligence_response,
)
from compliance.services.evidence import create_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
)
from compliance.services.procedures import draft_revision, submit_revision
from compliance.services.programs import activate_baseline, archive_program
from compliance.services.reports import generate_report
from compliance.services.workflow import (
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, Notification, Role
from governance.services.grc_work import close_stale
from tests.support.client import institutional_url
from tests.support.compliance import _passive_pdf_bytes, configured_baseline
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures
from work.models import TERMINAL_TASK_STATUSES, Task, TaskStatus
from work.reconciliation import reconcile_responsibilities

catalog_factory = _fixture_catalog_factory


@pytest.fixture
def archive_case(catalog_factory, user_factory, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    today = timezone.localdate()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="ARCHIVE-HISTORY", name="Archive history")
    baseline, item = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    prepare_procedures(program)
    program.refresh_from_db()
    campaign = start_campaign(
        program=program,
        actor=owner,
        reviewer=reviewer,
        name="Open campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
    )
    assessment = campaign.assessments.get()
    evidence = create_evidence(
        actor=owner,
        program=program,
        assessment=assessment,
        title="Preserved evidence",
        url="https://example.org/evidence",
    )
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD-ARCH",
        title="Open audit",
        audit_firm="Independent audit",
        scope="Controls",
        starts_on=today,
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=reviewer,
        reference="DIL-ARCH",
        title="Open request",
        request_text="Send records",
        received_on=today,
        response_due_date=today + timedelta(days=5),
        owner=owner,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="REP-ARCH",
        title="Original report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("audit.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="FIND-ARCH",
        title="Open finding",
        description="Follow up",
        owner=owner,
    )
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Remediation",
        description="Repair",
        owner=owner,
        due_date=today + timedelta(days=5),
    )
    test = item.tests.first()
    revision = draft_revision(test, owner, semver="2.0.0", name="Updated procedure")
    submit_revision(revision, owner, reviewer)
    reconcile_responsibilities({owner.pk, reviewer.pk})
    return SimpleNamespace(**locals())


@pytest.mark.django_db
def test_pending_responses_and_legacy_reminders_are_retired(archive_case):
    from compliance.services.diligences import review_diligence_response
    from compliance.services.findings import review_finding_response, submit_finding_response
    from core.review import notify

    case = archive_case
    finding_reply = submit_finding_response(
        case.finding, case.owner, response_text="Formal reply", semver="1.0.0"
    )
    diligence_reply = submit_diligence_response(
        case.diligence, case.owner, response_text="Audit reply", semver="1.0.0"
    )
    notify(
        case.owner,
        key=f"compliance-overdue:{case.assessment.pk}:legacy",
        title="Old reminder",
        message="Due",
        link="/",
    )
    old_notice = Notification.objects.get(dedup_key=f"compliance-overdue:{case.assessment.pk}:legacy")
    assert not old_notice.read_at
    archive(case)
    old_notice.refresh_from_db()
    assert old_notice.read_at
    for reply in (finding_reply, diligence_reply):
        reply.refresh_from_db()
        assert reply.status == "SUBMITTED"
        assert (
            Task.objects.get(source_key=f"{reply._meta.label_lower}:{reply.pk}:grc-pending").status
            == TaskStatus.CANCELLED
        )
    with pytest.raises(ProgramArchived):
        review_finding_response(finding_reply, case.reviewer, approve=True)
    with pytest.raises(ProgramArchived):
        review_diligence_response(diligence_reply, case.reviewer, approve=True)


def archive(case):
    return archive_program(case.program, case.owner, reason="Replaced by another program.")


def business_snapshot(case):
    records = [
        case.baseline,
        case.item,
        case.campaign,
        case.assessment,
        case.evidence,
        case.engagement,
        case.diligence,
        case.report,
        case.finding,
        case.action,
        case.revision,
    ]
    return {obj._meta.label_lower: type(obj).objects.filter(pk=obj.pk).values().get() for obj in records}


@pytest.mark.django_db
def test_archive_freezes_business_history_and_cancels_only_derived_work(archive_case):
    case = archive_case
    before = business_snapshot(case)
    original_file = case.report.file.read()
    generated_ids = list(
        Task.objects.filter(source_managed=True)
        .filter(Q(source_type="compliance") | Q(source_type__startswith="compliance."))
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .values_list("pk", flat=True)
    )
    assert generated_ids
    independent = dict(Task.objects.exclude(pk__in=generated_ids).values_list("pk", "status"))
    archived_program = archive(case)
    assert archived_program.status == ProgramStatus.ARCHIVED
    assert dict(Task.objects.filter(pk__in=independent).values_list("pk", "status")) == independent
    assert business_snapshot(case) == before
    assert case.report.file.open("rb").read() == original_file
    assert not Task.objects.filter(pk__in=generated_ids).exclude(status=TaskStatus.CANCELLED).exists()
    assert all(
        "Replaced by another program." in note
        for note in Task.objects.filter(pk__in=generated_ids).values_list("status_note", flat=True)
    )
    assert (
        AuditEvent.objects.filter(
            object_id=str(case.program.pk), action="COMPLIANCE_PROGRAM_ARCHIVED"
        ).count()
        == 1
    )
    notifications = Notification.objects.count()
    assert reconcile_archived_programs() == 0
    close_stale()
    reconcile_responsibilities({case.owner.pk, case.reviewer.pk})
    schedule_compliance_work()
    assert Notification.objects.count() == notifications
    assert not Task.objects.filter(pk__in=generated_ids).exclude(status=TaskStatus.CANCELLED).exists()
    assert business_snapshot(case) == before


@pytest.mark.django_db
@pytest.mark.parametrize("archived_program", [False, True])
def test_overdue_assessment_reminders_exclude_archived_programs(archive_case, archived_program):
    case = archive_case
    case.assessment.due_date = timezone.localdate() - timedelta(days=1)
    case.assessment.save()
    if archived_program:
        archive(case)
    before = business_snapshot(case)

    schedule_compliance_work()
    reminders = Notification.objects.filter(
        dedup_key__startswith=f"compliance-overdue:{case.assessment.pk}:",
        read_at__isnull=True,
    )
    assert reminders.exists() is not archived_program
    count = Notification.objects.count()
    schedule_compliance_work()
    assert reminders.exists() is not archived_program
    assert Notification.objects.count() == count
    assert business_snapshot(case) == before


@pytest.mark.django_db
def test_grc_overview_excludes_archived_priorities_and_posture(archive_case):
    from governance.services.dashboard import build_management_dashboard

    case = archive_case
    case.assessment.due_date = timezone.localdate() + timedelta(days=1)
    case.assessment.save()
    case.finding.severity = "HIGH"
    case.finding.save()
    urls = {
        reverse("compliance:assessment-detail", args=[case.assessment.pk]),
        reverse("compliance:finding-detail", args=[case.finding.pk]),
    }
    active = build_management_dashboard(case.owner, section="grc")
    assert urls <= {item["url"] for item in active["priorities"]}
    assert active["charts"]["compliance"]["total"] == 1

    archive(case)
    before = business_snapshot(case)
    archived = build_management_dashboard(case.owner, section="grc")
    assert urls.isdisjoint(item["url"] for item in archived["priorities"])
    assert archived["charts"]["compliance"]["total"] == 0
    assert archived["charts"]["compliance"]["state"] == "empty"
    assert business_snapshot(case) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "record",
    [
        "program",
        "baseline",
        "item",
        "campaign",
        "assessment",
        "evidence",
        "engagement",
        "diligence",
        "report",
        "finding",
        "action",
        "revision",
    ],
)
def test_stale_model_writes_and_deletes_are_rejected(archive_case, record):
    case = archive_case
    stale = getattr(case, record)
    archive(case)
    with pytest.raises(ProgramArchived):
        stale.save()
    with pytest.raises(ProgramArchived):
        stale.delete()


@pytest.mark.django_db
def test_services_m2m_and_queryset_deletion_cannot_change_archived_history(archive_case):
    case = archive_case
    archive(case)
    attempts = [
        lambda: submit_assessment(case.assessment, case.owner),
        lambda: close_external_audit_engagement(case.engagement, case.reviewer, justification="Close"),
        lambda: submit_diligence_response(case.diligence, case.owner, response_text="Reply"),
        lambda: draft_revision(case.test, case.owner, name="Change"),
        lambda: case.assessment.risks.clear(),
        lambda: case.item.services.clear(),
        lambda: type(case.evidence).objects.filter(pk=case.evidence.pk).delete(),
        lambda: create_external_audit_engagement(
            program=case.program,
            actor=case.reviewer,
            reference="NEW",
            title="New",
            audit_firm="Audit",
            scope="Controls",
            starts_on=timezone.localdate(),
        ),
    ]
    for attempt in attempts:
        with pytest.raises(ProgramArchived), transaction.atomic():
            attempt()


@pytest.mark.django_db
def test_legacy_archived_programs_reconcile_without_rewriting_sources(archive_case):
    case = archive_case
    before = business_snapshot(case)
    ComplianceProgram.objects.filter(pk=case.program.pk).update(status=ProgramStatus.ARCHIVED)
    assert reconcile_archived_programs() > 0
    assert reconcile_archived_programs() == 0
    assert business_snapshot(case) == before
    case.program.refresh_from_db()
    assert case.program.archived_at is None  # Do not invent missing historical metadata.


@pytest.mark.django_db
def test_unit_program_remains_independent(archive_case, unit):
    case = archive_case
    child = ComplianceProgram.objects.create(
        code="INDEPENDENT", name="Unit program", parent=case.program, unit=unit
    )
    archive(case)
    child.name = "Still editable"
    child.save()
    child.refresh_from_db()
    assert child.status == ProgramStatus.DRAFT
    assert child.name == "Still editable"


@pytest.mark.django_db
def test_archived_lists_api_details_and_exports(archive_case, client):
    case = archive_case
    archive(case)
    client.force_login(case.owner)
    prefix = "/api/v1/management/compliance"
    api = client.get(f"{prefix}/campaigns/{case.campaign.pk}/")
    assert api.status_code == 200
    assert api.json()["program_archived"] is True
    assert api.json()["status"] == "ACTIVE"
    assert client.get(f"{prefix}/campaigns/?program_archived=false").json()["count"] == 0
    assert client.get(f"{prefix}/campaigns/?program_archived=true").json()["count"] == 1
    denied = client.patch(
        f"{prefix}/programs/{case.program.pk}/", {"name": "Changed"}, content_type="application/json"
    )
    assert denied.status_code in {400, 403}
    assert client.post(
        f"{prefix}/campaigns/{case.campaign.pk}/cancel/", {"reason": "Cancel"}
    ).status_code in {400, 403}
    for route, record in [
        ("campaign", case.campaign),
        ("assessment", case.assessment),
        ("external-audit-engagement", case.engagement),
        ("external-audit-diligence", case.diligence),
        ("finding", case.finding),
        ("baseline", case.baseline),
    ]:
        page = client.get(institutional_url(reverse(f"compliance:{route}-detail", args=[record.pk])))
        assert page.status_code == 200, route
        assert "Read only — program archived." in page.content.decode(), route
    for route, title in [
        ("campaign", case.campaign.name),
        ("external-audit-engagement", case.engagement.title),
    ]:
        url = institutional_url(reverse(f"compliance:{route}-list"))
        assert title not in client.get(url).content.decode()
        assert title in client.get(url, {"program_archived": "true"}).content.decode()
    for format in ("CSV", "PDF"):
        report = ComplianceReport.objects.create(
            program=case.program, campaign=case.campaign, format=format, requested_by=case.owner
        )
        generate_report(report)
        report.refresh_from_db()
        assert report.status == ReportStatus.READY
        response = client.get(reverse("compliance:report-download", args=[report.pk]))
        assert response.status_code == 200
        assert b"".join(response.streaming_content)


@pytest.mark.django_db
def test_archive_freezes_unit_exception_and_keeps_institutional_program(catalog_factory, user_factory, unit):
    from compliance.services.programs import create_next_baseline
    from compliance.services.workflow import decide_exception, request_exception

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    parent_program = ComplianceProgram.objects.create(code="PARENT", name="Institutional")
    parent, _ = configured_baseline(parent_program, release, control, manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, manager)
    child = ComplianceProgram.objects.create(
        code="CHILD", name="Unit program", unit=unit, parent=parent_program
    )
    baseline, _ = create_next_baseline(child, release, manager, parent_revision=parent)
    item = baseline.controls.get()
    item.owner = manager
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    exception = request_exception(
        item,
        manager,
        justification="Temporary",
        compensating_controls="Review",
        valid_until=timezone.localdate() + timedelta(days=30),
    )
    archive_program(child, manager, reason="End of unit program")
    exception.refresh_from_db()
    assert exception.status == "REQUESTED"
    with pytest.raises(ProgramArchived):
        decide_exception(exception, reviewer, approve=True)
    assert (
        Task.objects.get(source_key=f"compliance.controlexception:{exception.pk}:grc-pending").status
        == TaskStatus.CANCELLED
    )
    parent_program.refresh_from_db()
    assert parent_program.status == ProgramStatus.ACTIVE


def wait_for_database_lock(pid, future):
    import time

    from django.db import connection

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not future.done():
        with connection.cursor() as cursor:
            cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
            if cursor.fetchone()[0]:
                return
        time.sleep(0.01)
    raise AssertionError("Expected an actual PostgreSQL lock wait")


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["edit", "review", "schedule", "reconcile"])
def test_archive_serializes_concurrent_mutation_and_workers(archive_case, operation):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection

    from compliance.services.procedures import review_revision

    case = archive_case
    backend_pid = Queue()
    before = business_snapshot(case)

    def concurrent_operation():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            try:
                if operation == "edit":
                    case.engagement.notes = "Concurrent change"
                    case.engagement.save()
                elif operation == "review":
                    review_revision(case.revision, case.reviewer, approve=True)
                elif operation == "schedule":
                    schedule_compliance_work()
                else:
                    reconcile_responsibilities({case.owner.pk, case.reviewer.pk})
            except ProgramArchived:
                return "frozen"
            return "worker completed"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            archive(case)
            future = pool.submit(concurrent_operation)
            wait_for_database_lock(backend_pid.get(timeout=15), future)
        assert future.result(timeout=30) == (
            "frozen" if operation in {"edit", "review"} else "worker completed"
        )
    assert business_snapshot(case) == before
    assert (
        not Task.objects.filter(source_type__startswith="compliance")
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .exists()
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_mutation_commits_before_waiting_archive(archive_case):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection

    case = archive_case
    backend_pid = Queue()

    def concurrent_archive():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            return archive(case).status
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            case.engagement.notes = "Change committed before archive"
            case.engagement.save()
            future = pool.submit(concurrent_archive)
            wait_for_database_lock(backend_pid.get(timeout=15), future)
        assert future.result(timeout=30) == ProgramStatus.ARCHIVED
    case.engagement.refresh_from_db()
    assert case.engagement.notes == "Change committed before archive"


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_archive_browser_journey(archive_case, request, settings, tmp_path, user_factory):
    import json
    import os
    import subprocess

    from django.test import Client

    from tests.support.paths import ARTIFACTS, REPO_ROOT

    case = archive_case
    live_server = request.getfixturevalue("live_server")
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    users = [case.owner, case.reviewer, user_factory(role=Role.AUDITOR)]
    clients = [Client() for _ in users]
    for client, user in zip(clients, users, strict=True):
        client.force_login(user)
    setup = {
        "baseURL": live_server.url,
        "ownerSession": clients[0].cookies["sessionid"].value,
        "reviewerSession": clients[1].cookies["sessionid"].value,
        "auditorSession": clients[2].cookies["sessionid"].value,
        "programURL": institutional_url(reverse("compliance:program-detail", args=[case.program.pk])),
        "campaignListURL": institutional_url(reverse("compliance:campaign-list")),
        "auditURL": institutional_url(
            reverse("compliance:external-audit-engagement-detail", args=[case.engagement.pk])
        ),
        "procedureURL": institutional_url(reverse("compliance:test-revisions", args=[case.test.pk])),
    }
    setup_file = tmp_path / "setup.json"
    setup_file.write_text(json.dumps(setup))
    setup_file.chmod(0o600)
    screenshots = ARTIFACTS / "acceptance" / "compliance-archive"
    screenshots.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--security-opt",
                "label=disable",
                "--network",
                "host",
                "-v",
                f"{REPO_ROOT}:/app:ro",
                "-v",
                f"{tmp_path}:/fixtures:ro",
                "-v",
                f"{screenshots}:/screenshots",
                "-w",
                "/app",
                "-e",
                "NODE_PATH=/work/node_modules",
                os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
                "node",
                "tests/acceptance/compliance-archive.browser.cjs",
            ],
            capture_output=True,
            text=True,
            timeout=150,
        )
    finally:
        setup_file.unlink(missing_ok=True)
    assert result.returncode == 0, result.stdout + result.stderr
    case.program.refresh_from_db()
    case.campaign.refresh_from_db()
    case.engagement.refresh_from_db()
    assert case.program.status == ProgramStatus.ARCHIVED
    assert case.campaign.status == "ACTIVE"
    assert case.engagement.status == "REPORT_RECEIVED"
    print(result.stdout)


@pytest.mark.django_db
def test_approved_results_and_ready_exports_remain_unchanged(archive_case):
    from compliance.services.workflow import approve_assessment
    from tests.support.compliance import complete_control_test

    case = archive_case
    complete_control_test(case.assessment, case.owner)
    case.assessment.result = "CONFORMS"
    case.assessment.actual_maturity = 3
    case.assessment.save()
    submit_assessment(case.assessment, case.owner)
    approve_assessment(case.assessment, case.reviewer)
    ready = ComplianceReport.objects.create(
        program=case.program, campaign=case.campaign, format="CSV", requested_by=case.owner
    )
    generate_report(ready)
    ready.refresh_from_db()
    original = ready.file.read()
    digest, snapshot = ready.sha256, ready.snapshot
    assert case.control.code.encode() in original
    archive(case)
    generate_report(ready)
    ready.refresh_from_db()
    assert ready.sha256 == digest and ready.snapshot == snapshot
    assert ready.file.open("rb").read() == original
    case.assessment.refresh_from_db()
    assert case.assessment.state == "APPROVED"
    new = ComplianceReport.objects.create(
        program=case.program, campaign=case.campaign, format="CSV", requested_by=case.owner
    )
    generate_report(new)
    new.refresh_from_db()
    assert case.control.code.encode() in new.file.read()
