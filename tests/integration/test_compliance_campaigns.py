from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    CampaignStatus,
    ComplianceProgram,
    ConformityResult,
    ControlCadence,
    ControlResponsibility,
    ControlTest,
    ExecutionMode,
    ProgramControl,
    ProgramStatus,
    ReportFormat,
    ResponsibilityKind,
    SCFControl,
)
from compliance.services.evidence import create_evidence, delete_evidence
from compliance.services.programs import (
    activate_baseline,
    archive_program,
    baseline_readiness,
    create_next_baseline,
    rebuild_baseline_controls,
    schedule_baseline_controls,
)
from compliance.services.workflow import (
    approve_assessment,
    cancel_campaign,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, Notification, Role
from governance.models import Service, ServiceType
from tests.support.client import institutional_url
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import complete_control_test as complete_control_test
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk

catalog_factory = _fixture_catalog_factory


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_campaign_cancellation_prevents_assessment_approval(catalog_factory, user_factory, unit):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent campaign transitions require PostgreSQL")
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-RACE", name="Concurrent cancellation")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Concurrent campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Deficiency recorded to test the concurrent decision."
    assessment.save()
    assessment.risks.add(create_risk(unit, executor))
    submit_assessment(assessment, executor)
    backend_pid = Queue()

    def approve_in_other_connection():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            try:
                approve_assessment(assessment, reviewer)
            except ValidationError:
                return "rejected"
            return "approved"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            cancel_campaign(campaign, executor, reason="Campaign cancelled during review")
            result = pool.submit(approve_in_other_connection)
            pid = backend_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            blocked = False
            while time.monotonic() < deadline and not result.done():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
                    blocked = cursor.fetchone()[0] > 0
                if blocked:
                    break
                time.sleep(0.01)
            assert blocked, "The approval must wait for the concurrent transaction."
        assert result.result(timeout=10) == "rejected"
    campaign.refresh_from_db()
    assessment.refresh_from_db()
    assert campaign.status == CampaignStatus.CANCELLED
    assert campaign.completed_at is None
    assert assessment.state == AssessmentState.SUBMITTED
    assert not assessment.findings.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["program", "campaign"])
def test_compliance_closure_api_rejects_nontext_reasons(client, catalog_factory, user_factory, kind):
    from compliance.models import AssessmentCampaign

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REASON", name="Closure justification")
    target = program
    url = f"/api/v1/management/compliance/programs/{program.pk}/archive/"
    if kind == "campaign":
        release, control, _ = catalog_factory()
        baseline, _ = configured_baseline(program, release, control, manager)
        target = AssessmentCampaign.objects.create(
            program=program,
            baseline=baseline,
            name="Campaign",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=5),
            status=CampaignStatus.ACTIVE,
            created_by=manager,
        )
        url = f"/api/v1/management/compliance/campaigns/{target.pk}/cancel/"
    initial_status = target.status
    client.force_login(manager)
    for value in (None, [], {}):
        assert client.post(url, {"reason": value}, content_type="application/json").status_code == 400
        target.refresh_from_db()
        assert target.status == initial_status
    assert client.post(url, {"reason": "Authorized closure"}).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("destination", ["other_unit", "institutional"])
def test_program_api_cannot_move_draft_outside_management_scope(
    client, unit, other_unit, user_factory, destination
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    parent = ComplianceProgram.objects.create(code="PARENT", name="Institutional")
    program = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=parent)
    client.force_login(manager)
    changes = {"unit": str(other_unit.pk)} if destination == "other_unit" else {"unit": None, "parent": None}
    response = client.patch(
        f"/api/v1/management/compliance/programs/{program.pk}/", changes, content_type="application/json"
    )
    assert response.status_code == 403
    program.refresh_from_db()
    assert program.unit == unit
    assert program.parent == parent


@pytest.mark.django_db
def test_compliance_api_campaign_review_recovery_and_report_job(client, catalog_factory, user_factory):
    from compliance.jobs import report_generate

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="API-JOURNEY", name="Full cycle")
    baseline, item = configured_baseline(program, release, control, manager)
    client.force_login(manager)
    base = "/api/v1/management/compliance/"
    plan_execution(baseline=baseline)
    assert client.post(base + f"baselines/{baseline.pk}/activate/").status_code == 200
    prepare_procedures(program)
    response = client.post(
        base + "campaigns/",
        {
            "program": str(program.pk),
            "name": "Campaign via API",
            "starts_on": str(timezone.localdate()),
            "due_date": str(timezone.localdate() + timedelta(days=30)),
            "controls": [str(item.pk)],
            "reviewer": reviewer.pk,
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    campaign = program.campaigns.get(pk=response.json()["id"])
    assessment = campaign.assessments.get()
    complete_control_test(assessment, manager)
    url = base + f"assessments/{assessment.pk}/"
    assert client.post(url + "submit/").status_code == 400
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    response = client.patch(
        url,
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": 3,
            "justification": "Control implemented",
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    assert client.post(url + "submit/").status_code == 400
    evidence = client.post(
        base + "evidence/",
        {
            "assessment": str(assessment.pk),
            "title": "Execution record",
            "file": evidence_file("Execution record"),
        },
    )
    assert evidence.status_code == 201
    assert client.post(url + "submit/").status_code == 200
    assert (
        client.patch(url, {"justification": "Improper change"}, content_type="application/json").status_code
        == 403
    )
    client.force_login(reviewer)
    assert client.post(url + "return/", {"notes": ""}).status_code == 400
    assert client.post(url + "return/", {"notes": "Detail the execution"}).status_code == 200
    client.force_login(manager)
    assert (
        client.patch(
            url, {"justification": "Detailed execution"}, content_type="application/json"
        ).status_code
        == 200
    )
    assert client.post(url + "submit/").status_code == 200
    client.force_login(reviewer)
    assert client.post(url + "approve/", {"notes": "Evidence checked"}).status_code == 200
    assert client.post(url + "approve/", {"notes": "Duplicate"}).status_code == 400
    campaign.refresh_from_db()
    assert campaign.status == CampaignStatus.COMPLETED
    report = client.post(base + "reports/", {"program": str(program.pk), "format": ReportFormat.PDF})
    assert report.status_code == 201
    result = report_generate({"report_id": report.json()["id"]})
    assert result["sha256"]
    download = client.get(base + f"reports/{report.json()['id']}/download/")
    assert download.status_code == 200
    assert b"".join(download.streaming_content).startswith(b"%PDF")


@pytest.mark.django_db
def test_readiness_campaign_cancellation_and_program_archival_complete_the_cycle(
    catalog_factory, user_factory, client
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CICLO", name="Full cycle program")
    baseline, _ = configured_baseline(program, release, control, manager)

    plan_execution(baseline=baseline)
    readiness = baseline_readiness(baseline)
    assert readiness
    assert all(item["ready"] for item in readiness)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign to cancel",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=manager,
        reviewer=reviewer,
    )
    assert campaign.status == CampaignStatus.ACTIVE

    with pytest.raises(ValidationError, match="reason"):
        cancel_campaign(campaign, manager, reason="")
    cancel_campaign(
        campaign,
        manager,
        reason="Campaign replaced by a new institutional calendar.",
    )
    campaign.refresh_from_db()
    assert campaign.status == CampaignStatus.CANCELLED
    assert campaign.cancelled_by == manager
    assert campaign.cancelled_at is not None

    with pytest.raises(ValidationError, match="reason for archiving the program"):
        archive_program(program, manager, reason="")
    archive_program(program, manager, reason="Program superseded by a new policy.")
    program.refresh_from_db()
    assert program.status == ProgramStatus.ARCHIVED
    assert program.archived_by == manager
    assert program.archived_at is not None
    with pytest.raises(ValidationError, match="program archived"):
        create_next_baseline(program, release, manager)
    with pytest.raises(ValidationError, match="program archived"):
        prepare_procedures(program)
        start_campaign(
            program=program,
            name="Improper campaign",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=30),
            actor=manager,
        )

    events = AuditEvent.objects.filter(object_id__in=[str(campaign.pk), str(program.pk)]).values_list(
        "action", flat=True
    )
    assert set(events) >= {
        "COMPLIANCE_CAMPAIGN_CANCELLED",
        "COMPLIANCE_PROGRAM_ARCHIVED",
    }

    client.force_login(manager)
    by_manager = f"By {manager.get_full_name() or manager.username}, "
    program_page = client.get(institutional_url(reverse("compliance:program-detail", args=[program.pk])))
    assert "Read only — program archived." in program_page.content.decode()
    assert by_manager in program_page.content.decode()
    campaign_page = client.get(institutional_url(reverse("compliance:campaign-detail", args=[campaign.pk])))
    assert by_manager in campaign_page.content.decode()


@pytest.mark.django_db
def test_cancelled_campaign_freezes_test_runs_and_evidence(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-FREEZE", name="Cancelled history")
    baseline, item = configured_baseline(program, release, control, manager)
    ControlTest.objects.create(
        program_control=item,
        name="Design test",
        objective="Validate the control design.",
        procedure="Inspect the configuration.",
        expected_result="Adequate configuration.",
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign with history",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
        controls=[item],
    )
    assessment = campaign.assessments.get()
    test_run = assessment.test_runs.get()
    evidence = create_evidence(
        actor=manager,
        program=program,
        assessment=assessment,
        title="Preserved evidence",
        upload=evidence_file("https://example.org/preserved-evidence"),
    )
    cancel_campaign(campaign, manager, reason="Execution closed without conclusion.")

    test_run.notes = "Later change attempt"
    with pytest.raises(ValidationError, match="Campaign tests terminated are immutable"):
        test_run.save()
    with pytest.raises(ValidationError, match="The campaign is not running"):
        create_evidence(
            actor=manager,
            program=program,
            assessment=assessment,
            title="New evidence",
            upload=evidence_file("https://example.org/new-evidence"),
        )
    evidence.title = "Change attempt"
    with pytest.raises(ValidationError, match="Ended campaign evidence is immutable"):
        evidence.save()
    with pytest.raises(ValidationError, match="End of campaign evidence cannot be deleted"):
        delete_evidence(actor=manager, evidence=evidence)

    client.force_login(manager)
    response = client.patch(
        f"/api/v1/management/compliance/test-executions/{test_run.pk}/",
        {"notes": "Attempt via API"},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["detail"] == ["The campaign is not running."]
    evidence.refresh_from_db()
    test_run.refresh_from_db()
    assert evidence.title == "Preserved evidence"
    assert test_run.notes == ""


@pytest.mark.django_db
def test_scheduler_does_not_create_work_for_an_archived_program(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ARCH-SCHED", name="Archived program")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    archive_program(program, manager, reason="Program replaced.")

    result = schedule_compliance_work()

    assert result["created"] == 0
    assert item.assessments.count() == 0
    assert program.campaigns.count() == 0


@pytest.mark.django_db
def test_scheduler_replaces_cancelled_work_without_overdue_alerts(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-SCHED", name="Cancelled campaign")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())
    yesterday = timezone.localdate() - timedelta(days=1)
    prepare_procedures(program)
    cancelled = start_campaign(
        program=program,
        name="Cancelled recurrence",
        starts_on=yesterday,
        due_date=yesterday,
        actor=manager,
        controls=[item],
    )
    cancelled_assessment = cancelled.assessments.get()
    cancel_campaign(cancelled, manager, reason="Execution replaced.")

    result = schedule_compliance_work()

    assert result["created"] == 1
    assert item.assessments.count() == 2
    assert program.campaigns.filter(status=CampaignStatus.ACTIVE).count() == 1
    assert not Notification.objects.filter(
        dedup_key__startswith=f"compliance-overdue:{cancelled_assessment.pk}:"
    ).exists()


@pytest.mark.django_db
def test_scheduler_does_not_recreate_a_same_day_cancelled_recurrence(
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-TODAY", name="Same-day recurrence")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())

    prepare_procedures(program)
    first = schedule_compliance_work()
    campaign = program.campaigns.get(status=CampaignStatus.ACTIVE)
    cancel_campaign(campaign, manager, reason="Recurrence cancelled for the current cycle.")
    second = schedule_compliance_work()

    assert first["created"] == 1
    assert second["created"] == 0
    assert program.campaigns.count() == 1
    assert not program.campaigns.filter(status=CampaignStatus.ACTIVE).exists()
    assert item.assessments.count() == 1


@pytest.mark.django_db
def test_readiness_validates_all_rasci_assignees_and_link_scope(
    catalog_factory, user_factory, unit, other_unit
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supporting = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    program = ComplianceProgram.objects.create(
        code="READY-SCOPE",
        name="Full readiness",
        unit=unit,
    )
    baseline, item = configured_baseline(program, release, control, manager)
    ControlResponsibility.objects.create(
        program_control=item,
        user=supporting,
        responsibility=ResponsibilityKind.SUPPORTIVE,
    )
    supporting.is_active = False
    supporting.save(update_fields=["is_active"])
    foreign_service = Service.objects.create(
        name="Service from another unit",
        service_type=ServiceType.TECHNICAL,
        description="Outside the program scope.",
        unit=other_unit,
    )
    item.services.add(foreign_service)

    readiness = {entry["label"]: entry for entry in baseline_readiness(baseline)}

    assert readiness["Valid RASCI matrix"]["ready"] is False
    assert readiness["Links in the scope"]["ready"] is False


@pytest.mark.django_db
def test_internal_program_list_is_paginated_in_groups_of_thirty(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    ComplianceProgram.objects.bulk_create(
        [ComplianceProgram(code=f"PAG-{index:02d}", name=f"Program {index:02d}") for index in range(31)]
    )
    client.force_login(manager)

    first = client.get(institutional_url(reverse("compliance:program-list")))
    second = client.get(
        reverse("compliance:program-list"),
        {**{"page": 2}, "scope_content": "institutional", "scope_unit": "all"},
    )

    assert first.status_code == 200
    assert first.context["page"].paginator.per_page == 30
    assert len(first.context["programs"]) == 30
    assert len(second.context["programs"]) == 1


@pytest.mark.django_db
def test_campaign_api_requires_explicit_controls_from_the_active_baseline(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="API-CAMP", name="Campaign through the API")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    client.force_login(manager)
    payload = {
        "program": str(program.pk),
        "name": "Explicit campaign",
        "starts_on": timezone.localdate().isoformat(),
        "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
    }

    missing = client.post(
        "/api/v1/management/compliance/campaigns/",
        payload,
        content_type="application/json",
    )
    valid = client.post(
        "/api/v1/management/compliance/campaigns/",
        {**payload, "controls": [str(item.pk)]},
        content_type="application/json",
    )

    assert missing.status_code == 400
    assert "controls" in missing.json()["error"]["detail"]
    assert valid.status_code == 201
    assert AssessmentState.DRAFT in {
        assessment.state for assessment in program.campaigns.get(pk=valid.json()["id"]).assessments.all()
    }


@pytest.mark.django_db
def test_campaign_rejects_mixed_local_and_central_control_selection(
    client, catalog_factory, user_factory, unit
):
    release, local_control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    central_control = SCFControl.objects.create(
        release=release,
        domain=local_control.domain,
        code="GOV-02",
        source_domain_name="Governance",
        title="Central control",
        description="Executed institutionally.",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="Was the central control executed?",
        weight=5,
        maturity_criteria={str(level): f"Level {level}" for level in range(6)},
        content_hash="f" * 64,
    )
    program = ComplianceProgram.objects.create(
        code="API-LOCAL",
        name="Unit campaign",
        unit=unit,
    )
    baseline, local_item = configured_baseline(program, release, local_control, manager)
    BaselineDirectControl.objects.create(
        baseline=baseline,
        control=central_control,
        rationale="Central control for testing.",
    )
    rebuild_baseline_controls(baseline)
    central_item = baseline.controls.get(control=central_control)
    central_item.owner = manager
    central_item.target_maturity = 3
    central_item.cadence = ControlCadence.ANNUAL
    central_item.execution_mode = ExecutionMode.CENTRAL
    central_item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    campaign_args = {
        "program": program,
        "name": "Mixed selection",
        "starts_on": timezone.localdate(),
        "due_date": timezone.localdate() + timedelta(days=30),
        "actor": manager,
        "controls": [local_item, central_item],
    }

    with pytest.raises(ValidationError, match="available for execution"):
        start_campaign(**campaign_args)

    client.force_login(manager)
    response = client.post(
        "/api/v1/management/compliance/campaigns/",
        {
            "program": str(program.pk),
            "name": campaign_args["name"],
            "starts_on": campaign_args["starts_on"].isoformat(),
            "due_date": campaign_args["due_date"].isoformat(),
            "controls": [str(local_item.pk), str(central_item.pk)],
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    assert "controls" in response.json()["error"]["detail"]
    assert program.campaigns.count() == 0


@pytest.mark.django_db
def test_unit_campaign_search_says_why_controls_are_left_out_and_names_their_owner(
    client, catalog_factory, user_factory, unit
):
    release, local_control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager.first_name, manager.last_name = "Ana", "Souza"
    manager.save()
    central_control = SCFControl.objects.create(
        release=release,
        domain=local_control.domain,
        code="GOV-02",
        source_domain_name="Governance",
        title="Central control",
        description="Executed institutionally.",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="Was the central control executed?",
        weight=5,
        maturity_criteria={str(level): f"Level {level}" for level in range(6)},
        content_hash="f" * 64,
    )
    program = ComplianceProgram.objects.create(code="SEARCH-LOCAL", name="Unit search", unit=unit)
    baseline, local_item = configured_baseline(program, release, local_control, manager)
    BaselineDirectControl.objects.create(baseline=baseline, control=central_control, rationale="Central.")
    rebuild_baseline_controls(baseline)
    central_item = baseline.controls.get(control=central_control)
    central_item.owner = manager
    central_item.target_maturity = 3
    central_item.cadence = ControlCadence.ANNUAL
    central_item.execution_mode = ExecutionMode.CENTRAL
    central_item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    start_campaign(
        program=program,
        name="Spring campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=manager,
        controls=[local_item],
    )
    client.force_login(manager)
    search = reverse("compliance:program-control-search", args=[program.pk])

    page = client.get(search, {"q": "GOV-02"})
    assert page.context["total"] == 0
    assert "GOV-02" in page.text and "assessed by the organizational program" in page.text
    assert "No controls found." not in page.text

    page = client.get(search, {"q": local_control.code})
    assert page.context["total"] == 1
    assert "Already in campaign Spring campaign" in page.text
    # People read by name, not by login.
    assert "Ana Souza" in page.text and manager.username not in page.text


@pytest.mark.django_db
def test_campaign_scope_by_filter_selects_all_matching_baseline_controls(
    client, catalog_factory, user_factory
):
    release, control, source = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="SCOPE", name="Scope by filter")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    client.force_login(manager)

    response = client.post(
        reverse("compliance:campaign-create", args=[program.pk]),
        {
            "name": "Campaign by domain",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "reviewer": "",
            "domains": [str(control.domain_id)],
        },
    )
    assert response.status_code == 302
    campaign = program.campaigns.get()
    assert list(campaign.assessments.values_list("program_control_id", flat=True)) == [item.pk]

    response = client.post(
        reverse("compliance:campaign-create", args=[program.pk]),
        {
            "name": "Campaign without scope",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "reviewer": "",
        },
    )
    assert response.status_code == 200
    assert "controls" in response.context["form"].errors
    assert program.campaigns.count() == 1

    search_response = client.get(
        reverse("compliance:program-control-search", args=[program.pk]),
        {"domains": [str(control.domain_id)]},
    )
    assert search_response.status_code == 200
    assert search_response.context["total"] == 1


@pytest.mark.django_db
def test_effective_control_list_flags_and_filters_controls_due_for_retest(
    client, catalog_factory, user_factory
):
    from compliance.permissions import scoped_programs
    from compliance.services.dashboard import compliance_posture

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="RETEST", name="Retest")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, manager)
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.save()
    create_evidence(
        actor=manager,
        program=program,
        assessment=assessment,
        title="Evidence",
        upload=evidence_file("https://example.org/evidence"),
    )
    submit_assessment(assessment, manager)
    approve_assessment(assessment, reviewer)

    posture = compliance_posture(scoped_programs(manager))
    assert posture["evaluated_count"] == 1
    assert posture["retest_due_count"] == 0

    item.refresh_from_db()
    item.next_due = timezone.localdate() - timedelta(days=1)
    item.save(update_fields=["next_due"])

    posture = compliance_posture(scoped_programs(manager))
    assert posture["evaluated_count"] == 0
    assert posture["retest_due_count"] == 1
    assert posture["rows"][0]["retest_due"] is True
    assert posture["rows"][0]["assessment"].pk == assessment.pk

    client.force_login(manager)
    response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "retest-due", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.status_code == 200
    assert response.context["total"] == 1
    assert response.context["page"].object_list[0]["program_control"] == item
    assert response.context["posture"]["retest_due_count"] == 1

    unfiltered = client.get(
        reverse("compliance:effective-control-list"),
        {"scope_content": "institutional", "scope_unit": "all"},
    )
    assert unfiltered.context["total"] == 1
    assert unfiltered.context["posture"]["evaluated_count"] == 0


@pytest.mark.django_db
def test_reviewer_queue_focus_campaign_filter_and_approve_and_open_next(
    client, catalog_factory, user_factory
):
    from compliance.services.dashboard import build_compliance_dashboard

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)

    def make_submitted_assessment(code):
        release, control, _ = catalog_factory(control_code=code)
        program = ComplianceProgram.objects.create(code=f"QUEUE-{code}", name=f"Queue {code}")
        baseline, _item = configured_baseline(program, release, control, manager)
        plan_execution(baseline=baseline)
        activate_baseline(baseline, manager)
        prepare_procedures(program)
        campaign = start_campaign(
            program=program,
            name=f"Campaign {code}",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=10),
            actor=manager,
            reviewer=reviewer,
        )
        assessment = campaign.assessments.get()
        complete_control_test(assessment, manager)
        assessment.result = ConformityResult.CONFORMS
        assessment.actual_maturity = 3
        assessment.save()
        create_evidence(
            actor=manager,
            program=program,
            assessment=assessment,
            title="Evidence",
            upload=evidence_file("https://example.org/evidence"),
        )
        submit_assessment(assessment, manager)
        return campaign, assessment

    campaign_a, assessment_a = make_submitted_assessment("QA-01")
    campaign_b, assessment_b = make_submitted_assessment("QB-01")

    dashboard = build_compliance_dashboard(reviewer)
    assert dashboard["review_queue_count"] == 2

    client.force_login(reviewer)
    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "review", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.status_code == 200
    assert {a.pk for a in response.context["page"].object_list} == {assessment_a.pk, assessment_b.pk}

    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "mine", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.context["total"] == 0

    client.force_login(manager)
    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "mine", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert {a.pk for a in response.context["page"].object_list} == {assessment_a.pk, assessment_b.pk}

    response = client.get(
        reverse("compliance:assessment-list"),
        {"campaign": str(campaign_a.pk), "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.context["total"] == 1
    assert response.context["page"].object_list[0].pk == assessment_a.pk

    client.force_login(reviewer)
    response = client.post(
        reverse("compliance:assessment-review", args=[assessment_a.pk, "approve"]),
        {"notes": "", "next": "1"},
    )
    assert response.status_code == 302
    assert response.url.split("?")[0] == reverse("compliance:assessment-detail", args=[assessment_b.pk])

    response = client.post(
        reverse("compliance:assessment-review", args=[assessment_b.pk, "approve"]),
        {"notes": "", "next": "1"},
    )
    assert response.status_code == 302
    redirect_path, _, redirect_query = response.url.partition("?")
    assert redirect_path == reverse("compliance:assessment-list")
    assert "focus=review" in redirect_query


@pytest.mark.django_db
def test_scheduler_does_not_duplicate_open_assessments(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, item = configured_baseline(program, release, control, executor, mode=ExecutionMode.CENTRAL)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    schedule_baseline_controls(baseline, executor, first_due=timezone.localdate())
    item.refresh_from_db()
    assert item.next_due == timezone.localdate()
    child_program = ComplianceProgram.objects.create(code="LOCAL", name="Unit", unit=unit, parent=program)
    child_baseline, child_item = configured_baseline(
        child_program,
        release,
        control,
        executor,
        parent_revision=baseline,
        mode=ExecutionMode.CENTRAL,
    )
    plan_execution(baseline=child_baseline)
    activate_baseline(child_baseline, executor)
    schedule_baseline_controls(child_baseline, executor, first_due=timezone.localdate())
    prepare_procedures(program)
    first = schedule_compliance_work()
    second = schedule_compliance_work()
    assert first["created"] == 1
    assert second["created"] == 0
    assert item.assessments.exclude(state=AssessmentState.APPROVED).count() == 1
    assert child_item.assessments.count() == 0


@pytest.mark.django_db
def test_dashboard_review_line_counts_every_unit_like_the_decision_list(
    client, catalog_factory, user_factory, unit
):
    from compliance.models import ControlAssessment
    from compliance.services.dashboard import build_compliance_dashboard
    from core.models import OrganizationUnit
    from tests.support.compliance_campaigns import running_campaign

    _manager, _campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ControlAssessment.objects.filter(pk=assessment.pk).update(state=AssessmentState.SUBMITTED)
    # An organizational (unit-less) program: its assessments sit on the institutional tab.
    ComplianceProgram.objects.filter(pk=assessment.campaign.program_id).update(unit=None)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(reviewer)
    reviewer._management_unit_scope = OrganizationUnit.objects.create(name="Elsewhere", code="ELSE")
    dashboard = build_compliance_dashboard(reviewer)
    listed = client.get(dashboard["urls"]["review_queue"]).context["page"]
    assert dashboard["review_queue_count"] == len(listed.object_list) == 1


@pytest.mark.django_db
def test_per_control_assignment_default_reviewer_and_per_control_sod(catalog_factory, user_factory, client):
    from compliance.models import BaselineDirectControl, ControlCadence
    from compliance.services.programs import rebuild_baseline_controls
    from compliance.services.workflow import reassign_assessment_reviewer

    release, control1, _ = catalog_factory()
    control2 = release.controls.create(
        domain=control1.domain,
        code="CTRL-02",
        title="Second Control",
        question="Q2",
        weight=1,
        source_order=2,
    )
    server_a = user_factory(role=Role.GOVERNANCE_MANAGER)
    server_b = user_factory(role=Role.GOVERNANCE_MANAGER)
    rev_default = user_factory(role=Role.COMPLIANCE_MANAGER)
    rev_override = user_factory(role=Role.COMPLIANCE_MANAGER)
    server_a.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)
    server_b.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)

    program = ComplianceProgram.objects.create(code="SOD-CTL", name="Per-control assignments")
    baseline, item1 = configured_baseline(program, release, control1, server_a)
    item1.default_reviewer = rev_default
    item1.save()
    BaselineDirectControl.objects.create(baseline=baseline, control=control2, rationale="Scope")
    rebuild_baseline_controls(baseline)
    item2 = baseline.controls.get(control=control2)
    item2.owner = server_b
    item2.target_maturity = 3
    item2.cadence = ControlCadence.QUARTERLY
    item2.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, server_a)
    prepare_procedures(program)

    # Default reviewer carries over to next baseline revision.
    next_draft, warnings = create_next_baseline(program, release, server_a)
    assert not warnings
    assert next_draft.controls.get(control=control1).default_reviewer == rev_default

    # Campaign cannot assign the same person as executor AND reviewer of the SAME control.
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        start_campaign(
            program=program,
            name="Self-review blocked",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=10),
            actor=server_a,
            controls=[item1, item2],
            reviewer=rev_override,
            control_reviewers={item2.pk: server_b},
        )

    # Server A executes control1 while reviewing control2 in the SAME campaign;
    # control1 inherits ProgramControl.default_reviewer (rev_default), control2 overrides executor/reviewer.
    campaign = start_campaign(
        program=program,
        name="Cross-control SoD",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=server_a,
        controls=[item1, item2],
        reviewer=rev_override,
        control_executors={item2.pk: server_b},
        control_reviewers={item2.pk: server_a},
    )
    a1 = campaign.assessments.get(program_control=item1)
    a2 = campaign.assessments.get(program_control=item2)
    assert a1.executor == server_a and a1.reviewer == rev_default
    assert a2.executor == server_b and a2.reviewer == server_a

    # Reassignment also enforces SoD per control (cannot assign a1's executor as a1's reviewer),
    # while allowing rev_override to be assigned to a1 even if reviewing other controls.
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_reviewer(a1, server_a, server_a, reason="Self review attempt")
    reassign_assessment_reviewer(a1, server_a, rev_override, reason="Valid reviewer change")
    a1.refresh_from_db()
    assert a1.reviewer == rev_override

    # Verify web UI form accepts per-control overrides on campaign creation.
    campaign.status = CampaignStatus.CANCELLED
    campaign.save()
    a1.state = AssessmentState.REMOVED
    a2.state = AssessmentState.REMOVED
    a1.save()
    a2.save()
    client.force_login(server_a)
    web_resp = client.post(
        reverse("compliance:campaign-create", args=[program.pk]),
        {
            "name": "Web per-control",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=7)).isoformat(),
            "controls": [str(item1.pk), str(item2.pk)],
            "reviewer": str(rev_override.pk),
            "control_assignments": json.dumps(
                {"executor": {str(item2.pk): str(server_b.pk)}, "reviewer": {str(item2.pk): str(server_a.pk)}}
            ),
        },
    )
    assert web_resp.status_code == 302
    web_campaign = program.campaigns.get(name="Web per-control")
    assert web_campaign.assessments.get(program_control=item1).reviewer == rev_default
    assert web_campaign.assessments.get(program_control=item2).reviewer == server_a

    # Also verify API campaign creation with control_assignments.
    cancel_campaign(web_campaign, server_a, reason="Check API overrides")
    api_resp = client.post(
        "/api/v1/management/compliance/campaigns/",
        {
            "program": str(program.pk),
            "name": "API per-control",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=7)).isoformat(),
            "controls": [str(item1.pk), str(item2.pk)],
            "reviewer": str(rev_override.pk),
            "control_assignments": [
                {"control": str(item2.pk), "executor": server_b.pk, "reviewer": server_a.pk}
            ],
        },
        content_type="application/json",
    )
    assert api_resp.status_code == 201
    api_campaign = program.campaigns.get(name="API per-control")
    assert api_campaign.assessments.get(program_control=item1).reviewer == rev_default
    assert api_campaign.assessments.get(program_control=item2).reviewer == server_a


@pytest.mark.django_db
def test_campaign_preview_and_create_on_a_large_baseline(catalog_factory, user_factory, client):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="LARGE", name="Large baseline")
    baseline, item = configured_baseline(program, release, control, manager)
    extra_controls = SCFControl.objects.bulk_create(
        [
            SCFControl(
                release=release, domain=control.domain, code=f"LARGE-{index}", title="Control", weight=1
            )
            for index in range(499)
        ]
    )
    BaselineDirectControl.objects.bulk_create(
        [BaselineDirectControl(baseline=baseline, control=extra) for extra in extra_controls]
    )
    extras = ProgramControl.objects.bulk_create(
        [
            ProgramControl(
                baseline=baseline,
                control=extra,
                owner=manager,
                target_maturity=3,
                cadence=ControlCadence.ANNUAL,
            )
            for extra in extra_controls
        ]
    )
    ControlResponsibility.objects.bulk_create(
        [
            ControlResponsibility(program_control=extra, user=manager, responsibility=role)
            for extra in extras
            for role in (ResponsibilityKind.RESPONSIBLE, ResponsibilityKind.ACCOUNTABLE)
        ]
    )
    rebuild_baseline_controls(baseline)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    client.force_login(manager)
    url = reverse("compliance:campaign-create", args=[program.pk])
    today = timezone.localdate().isoformat()
    data = {
        "name": "One control",
        "starts_on": today,
        "due_date": today,
        "controls": str(item.pk),
        "control_assignments": json.dumps({"reviewer": {str(item.pk): str(reviewer.pk)}}),
    }
    preview = client.post(url, {**data, "intent": "preview"})
    assert preview.status_code == 200
    markup = preview.content.decode()
    assert markup.count("data-assignment-role=") == 1000
    assert markup.count('name="control_assignments"') == 1
    assert 'name="executor_' not in markup and 'name="reviewer_' not in markup
    assert next(row for row in preview.context["campaign_preview"] if row["selected"])[
        "selected_reviewer_id"
    ] == str(reviewer.pk)
    assert not program.campaigns.exists()

    response = client.post(url, data)
    assert response.status_code == 302
    assessment = program.campaigns.get().assessments.get()
    assert assessment.program_control_id == item.pk
    assert assessment.reviewer == reviewer


@pytest.mark.django_db
def test_default_reviewer_enforces_human_active_sod_and_campaign_fallback(catalog_factory, user_factory):
    from core.models import UserIdentity

    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)
    alt_executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    alt_executor.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)
    campaign_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    viewer_only = user_factory(role=Role.VIEWER)
    inactive_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    inactive_reviewer.is_active = False
    inactive_reviewer.save(update_fields=["is_active"])
    technical_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    UserIdentity.objects.update_or_create(user=technical_reviewer, defaults={"technical_account": True})

    program = ComplianceProgram.objects.create(code="DEF-REV", name="Default reviewer invariants")
    baseline, item = configured_baseline(program, release, control, owner)

    for invalid in (owner, viewer_only, inactive_reviewer, technical_reviewer):
        item.default_reviewer = invalid
        with pytest.raises(ValidationError):
            item.full_clean()

    # Valid default_reviewer (alt_executor) saves cleanly; if a campaign later overrides executor to alt_executor,
    # start_campaign falls back to the campaign-level reviewer instead of failing with a self-review collision.
    item.default_reviewer = alt_executor
    item.full_clean()
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    prepare_procedures(program)

    campaign = start_campaign(
        program=program,
        name="Executor collides with control default reviewer",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=owner,
        controls=[item],
        reviewer=campaign_reviewer,
        control_executors={item.pk: alt_executor},
    )
    assessment = campaign.assessments.get()
    assert assessment.executor == alt_executor
    assert assessment.reviewer == campaign_reviewer
