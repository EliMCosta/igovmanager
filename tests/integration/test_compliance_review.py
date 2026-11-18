from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from compliance.models import BaselineDirectControl, ComplianceProgram, ControlException, ExceptionStatus
from compliance.services.workflow import decide_exception
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory


@pytest.mark.django_db
def test_direct_control_update_rejects_other_catalog_and_preserves_baseline(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    _, other_control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REVIEW", name="Review")
    baseline, item = configured_baseline(program, release, control, manager)
    direct = baseline.direct_controls.get()
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/management/compliance/direct-controls/{direct.pk}/",
        {"control": str(other_control.pk), "rationale": "Invalid change"},
        content_type="application/json",
    )
    assert response.status_code == 400
    direct.refresh_from_db()
    assert direct.control_id == control.pk
    assert direct.rationale == "DSR"
    assert baseline.controls.get().pk == item.pk


@pytest.mark.django_db
def test_direct_control_update_can_correct_an_invalid_request(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CORRECT", name="Correction")
    baseline, _ = configured_baseline(program, release, control, manager)
    direct = baseline.direct_controls.get()
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/management/compliance/direct-controls/{direct.pk}/",
        {"rationale": "Revised justification"},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert BaselineDirectControl.objects.get(pk=direct.pk).rationale == "Revised justification"
    assert baseline.controls.get().origins[0]["rationale"] == "Revised justification"


@pytest.mark.django_db
def test_program_deletion_preserves_history(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="HISTORY", name="History")
    configured_baseline(program, release, control, manager)
    client.force_login(manager)
    response = client.delete(f"/api/v1/management/compliance/programs/{program.pk}/")
    assert response.status_code == 409
    assert program.baselines.count() == 1
    empty = ComplianceProgram.objects.create(code="EMPTY", name="Empty draft")
    assert client.delete(f"/api/v1/management/compliance/programs/{empty.pk}/").status_code == 204


@pytest.mark.django_db
def test_expired_exception_cannot_be_approved_but_can_be_rejected(catalog_factory, user_factory, unit):
    from compliance.services.programs import activate_baseline, create_next_baseline
    from tests.support.planning_helpers import plan_execution

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXPIRED", name="Expired exception")
    baseline, _ = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    child = ComplianceProgram.objects.create(
        code="EXPIRED-UNIT", name="Local program", unit=unit, parent=program
    )
    inherited, _ = create_next_baseline(child, release, manager, parent_revision=baseline)
    exception = ControlException(
        program_control=inherited.controls.get(),
        justification="Justification",
        compensating_controls="Manual control",
        valid_until=timezone.localdate() + timedelta(days=1),
        requested_by=manager,
    )
    exception.full_clean()
    exception.save()
    ControlException.objects.filter(pk=exception.pk).update(
        valid_until=timezone.localdate() - timedelta(days=1)
    )
    with pytest.raises(ValidationError, match="validity of the exception"):
        decide_exception(exception, reviewer, approve=True)
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REQUESTED
    assert exception.decided_at is None
    decide_exception(exception, reviewer, approve=False, notes="Validity ended")
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REJECTED


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["assessment", "test", "web", "evidence"])
def test_cancelled_campaign_rejects_an_execution_already_in_flight(
    client,
    catalog_factory,
    user_factory,
    operation,
):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection, transaction

    from compliance.models import AssessmentState, ControlTest
    from compliance.services.programs import activate_baseline
    from compliance.services.workflow import cancel_campaign, start_campaign
    from tests.support.planning_helpers import plan_execution

    if connection.vendor != "postgresql":
        pytest.skip("Row locking requires PostgreSQL")
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="RACE", name="Concurrency")
    baseline, item = configured_baseline(program, release, control, manager)
    ControlTest.objects.create(
        program_control=item,
        name="Sample",
        objective="Verify",
        procedure="Inspect",
        expected_result="Compliant",
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    execution = assessment.test_runs.get()
    client.force_login(manager)
    backend_pid = Queue()

    def save_in_other_connection():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            if operation == "assessment":
                return client.patch(
                    f"/api/v1/management/compliance/assessments/{assessment.pk}/",
                    {"result": "NONCONFORMING", "actual_maturity": 1},
                    content_type="application/json",
                ).status_code
            if operation == "test":
                return client.patch(
                    f"/api/v1/management/compliance/test-executions/{execution.pk}/",
                    {"result": "FAIL"},
                    content_type="application/json",
                ).status_code
            if operation == "evidence":
                return client.post(
                    "/api/v1/management/compliance/evidence/",
                    {
                        "assessment": str(assessment.pk),
                        "title": "Late evidence",
                        "file": evidence_file("Late evidence"),
                    },
                ).status_code
            return client.post(
                f"/manage/management/compliance/assessments/{assessment.pk}/execute/",
                {
                    "result": "NONCONFORMING",
                    "actual_maturity": 1,
                    "justification": "Late save",
                    "tests-TOTAL_FORMS": "1",
                    "tests-INITIAL_FORMS": "1",
                    "tests-MIN_NUM_FORMS": "0",
                    "tests-MAX_NUM_FORMS": "1000",
                    "tests-0-id": str(execution.pk),
                    "tests-0-result": "FAIL",
                    "tests-0-notes": "Failure",
                },
            ).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            cancel_campaign(campaign, manager, reason="Concurrent cancellation")
            result = pool.submit(save_in_other_connection)
            pid = backend_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not result.done():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0] > 0:
                        break
                time.sleep(0.01)
        assert result.result(timeout=10) in {400, 403}
    assessment.refresh_from_db()
    execution.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    assert assessment.result == ""
    assert execution.result == ""
    assert not assessment.evidence.exists()


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_diligence_send_waits_for_a_concurrent_extension_request(user_factory):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection, transaction

    from compliance.models import DiligenceResponseStatus, ExternalAuditDiligenceStatus
    from compliance.services.diligences import (
        create_external_audit_diligence,
        create_external_audit_engagement,
        request_diligence_extension,
        review_diligence_response,
        send_diligence_response,
        submit_diligence_response,
    )

    if connection.vendor != "postgresql":
        pytest.skip("Row locking requires PostgreSQL")
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DIL-RACE", name="Concurrent request")
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD",
        title="Audit",
        audit_firm="External audit",
        scope="Controls",
        starts_on=timezone.localdate(),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=reviewer,
        reference="DIL",
        title="Request",
        request_text="Request text",
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate() + timedelta(days=5),
        owner=owner,
    )
    response = submit_diligence_response(diligence, owner, response_text="Complete response")
    review_diligence_response(response, reviewer, approve=True)
    backend_pid = Queue()

    def send_in_other_connection():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            try:
                send_diligence_response(response, reviewer, delivery_reference="Concurrent protocol")
            except ValidationError:
                return "rejected"
            return "sent"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            request_diligence_extension(
                diligence,
                owner,
                requested_due_date=timezone.localdate() + timedelta(days=10),
                justification="Additional sample",
            )
            result = pool.submit(send_in_other_connection)
            pid = backend_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not result.done():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0] > 0:
                        break
                time.sleep(0.01)
        assert result.result(timeout=10) == "rejected"
    response.refresh_from_db()
    diligence.refresh_from_db()
    assert response.status == DiligenceResponseStatus.APPROVED
    assert response.sent_at is None
    assert diligence.status == ExternalAuditDiligenceStatus.UNDER_REVIEW


@pytest.fixture
def execution_case(catalog_factory, user_factory):
    from compliance.models import ControlTest
    from compliance.services.programs import activate_baseline
    from compliance.services.workflow import start_campaign
    from tests.support.planning_helpers import plan_execution

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXECUTION", name="Execution")
    baseline, item = configured_baseline(program, release, control, manager)
    ControlTest.objects.create(
        program_control=item,
        name="Sample",
        objective="Verify",
        procedure="Inspect",
        expected_result="Compliant",
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
    )
    return campaign.assessments.get(), manager, reviewer


@pytest.mark.django_db
def test_assessment_review_buttons_respect_the_designated_reviewer(
    client, execution_case, user_factory, unit
):
    from compliance.services.workflow import submit_assessment

    assessment, executor, reviewer = execution_case
    assessment.result = "NONCONFORMING"
    assessment.actual_maturity = 1
    assessment.justification = "Failure identified in testing."
    assessment.save()
    execution = assessment.test_runs.get()
    execution.result = "FAIL"
    execution.save()
    from tests.support.risk_governance import create_risk

    assessment.risks.add(create_risk(unit, executor))
    submit_assessment(assessment, executor)
    other_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(other_reviewer)
    response = client.get(f"/manage/management/compliance/assessments/{assessment.pk}/")
    assert response.status_code == 200
    assert response.context["can_review"] is False
    assert f"/assessments/{assessment.pk}/approve/" not in response.content.decode()
    client.force_login(reviewer)
    response = client.get(f"/manage/management/compliance/assessments/{assessment.pk}/")
    assert response.context["can_review"] is True
    assert f"/assessments/{assessment.pk}/approve/" in response.content.decode()


@pytest.mark.django_db
def test_assessment_execution_displays_missing_formset_errors_without_saving(client, execution_case):
    assessment, executor, _ = execution_case
    client.force_login(executor)
    url = f"/manage/management/compliance/assessments/{assessment.pk}/execute/"
    response = client.post(url, {"result": "NONCONFORMING", "actual_maturity": 1})
    assert response.status_code == 200
    errors = response.context["formset"].non_form_errors()
    assert errors
    assert str(errors[0]) in response.content.decode()
    assessment.refresh_from_db()
    assert assessment.result == ""
    response = client.get(url)
    assert response.content.decode().count('id="id_tests-0-id"') == 1


@pytest.mark.django_db
def test_exception_form_handles_a_control_that_does_not_accept_exceptions(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="NO-EXCEPTION", name="Local control")
    _, item = configured_baseline(program, release, control, manager)
    client.force_login(manager)
    response = client.post(
        f"/manage/management/compliance/program-controls/{item.pk}/exceptions/create/",
        {
            "justification": "Preserved justification",
            "compensating_controls": "Manual review",
            "valid_until": timezone.localdate() + timedelta(days=5),
        },
    )
    assert response.status_code == 200
    assert "Only inherited organizational control accepts exception" in response.content.decode()
    assert response.context["form"]["justification"].value() == "Preserved justification"
    assert not item.exceptions.exists()


@pytest.mark.django_db
def test_reviewer_recipients_require_review_role_in_the_program_unit(unit, other_unit, user_factory):
    from compliance.permissions import can_review_program
    from compliance.services.diligences import _reviewers
    from compliance.services.workflow import _program_reviewers
    from core.models import AccessRole, Capability, RoleAssignment

    actor = user_factory(role=None)
    for code, capabilities, role_unit in (
        ("REVIEWER_B", ["compliance.programs.read", "compliance.programs.review"], other_unit),
        ("ORDINARY_A", ["portfolio.services.read"], unit),
    ):
        role = AccessRole.objects.create(code=code, name=code)
        role.capabilities.set(Capability.objects.filter(code__in=capabilities))
        RoleAssignment.objects.create(user=actor, role=role, unit=role_unit)
    program = ComplianceProgram.objects.create(code="UNIT-A", name="Unit A", unit=unit)
    assert not can_review_program(actor, program)
    assert not _program_reviewers(program).filter(pk=actor.pk).exists()
    assert not _reviewers(program).filter(pk=actor.pk).exists()
