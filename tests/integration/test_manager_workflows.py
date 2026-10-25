from datetime import date, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services.imports import _normalize_row
from governance.services.oversight import approve_contract_review, submit_contract_review
from governance.services.planning import (
    decide_plan_revision,
    set_planning_indicator_measurement,
    submit_plan_revision,
)
from tests.support.contract_integrity import month_period
from tests.support.contracts import contract as contract_fixture
from tests.support.contracts import supplier as supplier
from tests.support.financial_permissions import grant_financial_operator
from tests.support.governance_oversight import reference as reference
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _decision as _decision
from tests.support.planning import submit_ended_period
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_workspace import planning_case as planning_fixture
from work.models import Task
from work.services import assign_task

contract = contract_fixture
planning_case = planning_fixture

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("kind", ["instrument", "financial"])
def test_duplicate_contract_child_preserves_form_and_existing_record(client, user_factory, contract, kind):
    actor = user_factory(role=Role.CONTRACT_INSPECTOR)
    if kind == "financial":
        grant_financial_operator(actor, contract.unit)
    client.force_login(actor)
    client.raise_request_exception = False
    data = (
        {
            "instrument_type": "ORIGINAL",
            "sequence": 0,
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "value": "100",
        }
        if kind == "instrument"
        else {
            "budget_exception_reason": "Test fixture: duplicate document without a budget allocation.",
            "entry_type": "SETTLEMENT",
            "reference": "NF-1",
            "occurred_on": "2026-01-01",
            "fiscal_year": 2026,
            "amount": "100",
        }
    )
    route = reverse(f"management:{kind}-create", args=[contract.pk])
    assert client.post(route, data).status_code == 302
    response = client.post(route, data)
    assert response.status_code == 200
    assert response.context["form"].non_field_errors()


def test_import_rejects_invalid_dates_money_and_status():
    data = {
        "number": "REVIEW",
        "year": "2026",
        "supplier_name": "Supplier",
        "tax_id": "11222333000181",
        "tax_country": "BR",
        "object": "Object",
        "unit": "TIC",
        "manager": "Manager",
        "technical_reviewer": "Inspector",
        "start_date": "2026-01-01",
        "end_date": "31/02/2027",
        "value": "one thousand",
        "status": "NOT RENEWEDD",
    }
    normalized, messages, fatal = _normalize_row(data)
    assert fatal
    assert any("end_date" in message for message in messages)
    assert any("value" in message for message in messages)
    assert any("status" in message for message in messages)


def test_export_preserves_selected_unit_in_worker(client, user_factory, contract, other_unit):
    from governance.services.exports import generate_export

    actor = user_factory(role=Role.CONTRACT_MANAGER)
    m.Contract.objects.create(
        number="OUTSIDE",
        year=2026,
        object="Other unit contract",
        supplier=contract.supplier,
        unit=other_unit,
    )
    client.force_login(actor)
    client.post(reverse("management:unit-scope-select"), {"unit": str(contract.unit_id)})
    response = client.get(reverse("management:contract-list"))
    assert [x.pk for x in response.context["page"]] == [contract.pk]
    response = client.post(reverse("management:export-create", args=["CSV"]))
    assert response.status_code == 302
    # Worker loads a new user instance, without the request's transient unit scope.
    export = m.ExportRequest.objects.select_related("requested_by").get()
    generate_export(export)
    assert b"OUTSIDE" not in bytes(export.content)
    assert contract.display_number.encode() in bytes(export.content)


@pytest.mark.parametrize("outcome", ["RETURNED", "APPROVED"])
def test_submitted_plan_survives_person_name_change(planning_case, outcome):
    manager, approver, cycle, foundation, need, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    manager.first_name = "Name updated in the directory"
    manager.save(update_fields=["first_name"])
    decide = _approve_plan if outcome == "APPROVED" else decide_plan_revision
    decide(revision, approver, **(_decision("NAME-CHANGE") | {"outcome": outcome}))
    revision.refresh_from_db()
    assert revision.state == outcome
    assert "Name updated in the directory" not in str(revision.snapshot)


@pytest.mark.parametrize("assigner", ["manager", "admin"])
def test_monitoring_recorder_reassignment_allows_new_recorder_to_decide(
    planning_case, user_factory, assigner
):
    manager, approver, cycle, foundation, need, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("APPROVE"))
    revision.refresh_from_db()
    period = revision.monitoring_periods.first()
    for objective in m.ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision):
        m.PlanningObjectiveUpdate.objects.create(
            period=period,
            objective_version=objective,
            status="ACTIVE",
            # Matches the key-result rollup: the measurement below stays at the 99.0 baseline.
            progress_percent=0,
            narrative="In progress",
            updated_by=manager,
        )
    m.PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status="ACTIVE",
        progress_percent=25,
        narrative="In progress",
        updated_by=manager,
    )
    for commitment in m.PlanningIndicatorCommitment.objects.filter(plan_revision=revision):
        set_planning_indicator_measurement(
            period, manager, commitment=commitment, actual_value=99, narrative="Measurement"
        )
    submit_ended_period(period, manager, approver, lessons_learned="Record decisions early.")
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER)
    cycle.final_body.members.add(replacement)
    if assigner == "admin":
        actor = user_factory(role=Role.ADMIN)
        RoleAssignment.objects.create(user=actor, role=Role.GOVERNANCE_MANAGER, unit=None)
        from tests.support.work import grant_work_management

        grant_work_management(actor)
    else:
        actor = manager
    task = Task.objects.create(
        title="Review report",
        assignee=approver,
        origin="MODULE",
        kind="REVIEW",
        source_managed=True,
        source_type="governance",
        source_object_id=str(period.pk),
        source_key=f"review:{period.pk}",
        source_snapshot={
            "domain_key": "planejamento",
            "model_label": "governance.planningmonitoringperiod",
            "assignment_field": "decision_recorder",
        },
    )
    with pytest.raises(ValidationError, match="differ from the submitter"):
        assign_task(actor=actor, task=task, assignee=manager)
    period.refresh_from_db()
    assert period.decision_recorder_id == approver.pk
    assign_task(actor=actor, task=task, assignee=replacement)
    period.refresh_from_db()
    assert period.decision_recorder_id == replacement.pk
    assert (
        not m.IndicatorMeasurement.objects.filter(source_monitoring_period=period, state="REVIEW")
        .exclude(reviewer=replacement)
        .exists()
    )
    manager.first_name = "Name updated during monitoring"
    manager.save(update_fields=["first_name"])
    from governance.services.planning import decide_monitoring_period

    with pytest.raises(ValidationError, match="assigned decision recorder"):
        decide_monitoring_period(period, approver, **_decision("OLD-RECORDER"))
    decide_monitoring_period(period, replacement, **_decision("NEW-RECORDER"))
    period.refresh_from_db()
    assert period.state == "APPROVED"


def test_deactivating_user_with_open_tasks_explains_and_links_to_them(client, user_factory):
    from tests.support.work import grant_work_management

    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    target = user_factory(role=Role.VIEWER)
    open_task = Task.objects.create(title="User's pending item", created_by=admin, assignee=target)
    Task.objects.create(title="Someone else's pending item", created_by=admin, assignee=admin)
    client.force_login(admin)

    response = client.post(
        reverse("management:responsible-edit", args=[target.pk]),
        {"username": target.username, "first_name": "", "last_name": "", "email": ""},
    )

    assert response.status_code == 200
    body = response.content.decode()
    assert "Reassign open tasks before disabling the user." in body
    link = f"{reverse('management:task-list')}?tab=managed&assignee={target.pk}"
    assert f'href="{link.replace("&", "&amp;")}"' in body
    target.refresh_from_db()
    assert target.is_active
    assert list(client.get(link).context["page"].object_list) == [open_task]


def test_compliance_finding_task_is_reassigned_through_the_task(user_factory):
    from compliance.models import (
        ComplianceFinding,
        ComplianceProgram,
        ExternalAuditEngagement,
        ExternalAuditReport,
    )
    from core.models import AuditEvent
    from tests.support.work import grant_work_management

    today = timezone.localdate()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER)
    reader = user_factory(role=Role.VIEWER)
    actor = user_factory(role=Role.COMPLIANCE_MANAGER)
    grant_work_management(actor)
    program = ComplianceProgram.objects.create(code="REATRIB", name="Program with reassigned finding")
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-REATRIB",
        title="External audit",
        audit_firm="External Auditors",
        scope="Program controls.",
        starts_on=today - timedelta(days=10),
        status="REPORT_RECEIVED",
        registered_by=actor,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-REATRIB",
        title="Audit report",
        issuer=engagement.audit_firm,
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today + timedelta(days=5),
        file="compliance/external-audit-reports/reatrib.pdf",
        original_name="reatrib.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=actor,
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="AE-REATRIB",
        title="Finding with absent owner",
        description="Failure pointed out by the audit.",
        owner=owner,
        response_due_date=today + timedelta(days=5),
    )
    task = Task.objects.get(source_type="compliance", source_object_id=str(finding.pk))
    assert task.assignee == owner

    with pytest.raises(ValidationError, match="does not act within the scope of the program"):
        assign_task(actor=actor, task=task, assignee=reader)
    with pytest.raises(ValidationError, match="already responsible"):
        assign_task(actor=actor, task=task, assignee=owner)
    finding.refresh_from_db()
    assert finding.owner == owner

    assign_task(actor=actor, task=task, assignee=replacement, reason="Owner on vacation")
    finding.refresh_from_db()
    task.refresh_from_db()
    assert finding.owner == replacement
    assert task.assignee == replacement and not task.is_terminal
    assert AuditEvent.objects.filter(
        action="WORKFLOW_REASSIGN",
        object_id=str(finding.pk),
        metadata__to=replacement.pk,
        metadata__reason="Owner on vacation",
    ).exists()
    assert task.activities.filter(event_type="ASSIGNED", metadata__reason="Owner on vacation").exists()
    owner.is_active = False
    owner.save(update_fields=["is_active"])


def test_addendum_shortens_contract_validity(contract):
    today = timezone.localdate()
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=today - timedelta(days=100),
        end_date=today + timedelta(days=365),
        value=100,
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ADDENDUM",
        sequence=1,
        end_date=today + timedelta(days=30),
        value=90,
    )
    contract.refresh_from_db()
    assert contract.current_end_date == today + timedelta(days=30)


@pytest.fixture
def review_case(user_factory, unit, contract):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    indicator = m.PerformanceIndicator.objects.create(
        code="REVIEW-IMR",
        name="Monthly IMR",
        description="Measurement",
        unit=unit,
        owner=inspector,
        contract=contract,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=reference(m.ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction="AT_LEAST",
        target_value=99,
        periodicity="MONTHLY",
        calculation_method="Documentary measurement",
    )
    plan_execution(indicator=indicator)
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        actual_value=95,
        deduction_amount=100,
        measured_by=inspector,
        state="APPROVED",
        approved_by=reviewer,
    )
    return inspector, reviewer, measurement


def test_review_displays_final_totals_before_approval(review_case, contract, client):
    inspector, reviewer, measurement = review_case
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(date(2026, 1, 1)),
        prepared_by=inspector,
        summary="Apply the measured deduction",
        gross_amount=1000,
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    review.measurements.add(measurement)
    submit_contract_review(review, inspector, reviewer)
    from django.db import transaction

    with transaction.atomic(), pytest.raises(ValidationError, match="immutable"):
        review.measurements.clear()
    with transaction.atomic(), pytest.raises(ValidationError, match="immutable"):
        measurement.contract_reviews.remove(review)
    client.force_login(reviewer)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    displayed = response.context["performance_reviews"][0]
    assert displayed.deduction_amount == 100 and displayed.accepted_amount == 900
    approve_contract_review(review, reviewer)
    review.refresh_from_db()
    assert review.deduction_amount == 100 and review.accepted_amount == 900


def test_review_api_validates_reviewer_and_return_reason(review_case, contract, client):
    inspector, reviewer, measurement = review_case
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(date(2026, 1, 1)),
        prepared_by=inspector,
        summary="Monthly inspection",
        gross_amount=1000,
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    review.measurements.add(measurement)
    url = f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/"
    client.force_login(inspector)
    for value in ("invalid-user", 10**80, [], {}, None):
        response = client.post(url + "submit/", {"reviewer": value}, content_type="application/json")
        assert response.status_code == 400
        assert "reviewer" in response.json()["error"]["detail"]
        review.refresh_from_db()
        assert review.state == m.MeasurementState.DRAFT
        assert review.reviewer_id is None
    assert client.post(url + "submit/", {"reviewer": reviewer.pk}).status_code == 200
    client.force_login(reviewer)
    for value in ([], {"text": "Correction"}, None):
        response = client.post(url + "return/", {"reason": value}, content_type="application/json")
        assert response.status_code == 400
        assert "reason" in response.json()["error"]["detail"]
        review.refresh_from_db()
        assert review.state == m.MeasurementState.REVIEW
    assert client.post(url + "return/", {"reason": "Detail the measurement"}).status_code == 200
    review.refresh_from_db()
    assert review.state == m.MeasurementState.RETURNED


def test_need_api_rejects_invalid_scores_without_changing_priority(planning_case, client):
    manager, _, _, foundation, need, _, _ = planning_case
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(
        state=m.PlanningFoundationState.DIAGNOSIS_DRAFT
    )
    scores = list(m.PlanningNeedScore.objects.filter(need=need).select_related("criterion"))
    original = {score.criterion.code: score.value for score in scores}
    client.force_login(manager)
    url = f"/api/v1/management/planning/needs/{need.pk}/score/"
    for value in ("invalid", None, 1.5, {}, []):
        payload = {"scores": {code: {"value": value, "rationale": "Assessment"} for code in original}}
        assert client.post(url, payload, content_type="application/json").status_code == 400
        assert (
            dict(m.PlanningNeedScore.objects.filter(need=need).values_list("criterion__code", "value"))
            == original
        )
    payload = {"scores": {code: {"value": 3, "rationale": "Assessment"} for code in original}}
    assert client.post(url, payload, content_type="application/json").status_code == 200
    assert set(m.PlanningNeedScore.objects.filter(need=need).values_list("value", flat=True)) == {3}


def test_review_rejects_measurement_from_another_month(review_case, contract):
    inspector, reviewer, measurement = review_case
    january = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(date(2026, 1, 1)),
        prepared_by=inspector,
        summary="January",
        gross_amount=1000,
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    january.measurements.add(measurement)
    submit_contract_review(january, inspector, reviewer)
    approve_contract_review(january, reviewer)
    february = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(date(2026, 2, 1)),
        prepared_by=inspector,
        summary="February",
        gross_amount=1000,
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    february.measurements.add(measurement)
    with pytest.raises(ValidationError, match="monitoring period"):
        submit_contract_review(february, inspector, reviewer)
    february.refresh_from_db()
    assert february.state == "DRAFT"
    assert measurement.contract_reviews.filter(state="APPROVED").count() == 1


def test_contract_review_edit_filters_measurements_to_the_period(review_case, contract, client):
    inspector, reviewer, measurement = review_case
    client.force_login(inspector)
    url = reverse("management:contract-review-create", args=[contract.pk])
    payload = {
        "kind": "ONE_OFF",
        "period_start": "2026-02-01",
        "period_end": "2026-02-10",
        "summary": "February",
        "gross_amount": "1000",
        "recommendation": "ACCEPT_WITH_DEDUCTION",
        "measurements": [str(measurement.pk)],
    }
    response = client.post(url, payload)
    assert response.status_code == 200
    assert "measurements" in response.context["form"].errors
    assert not m.ContractPerformanceReview.objects.exists()
    assert measurement.indicator in response.context["unmeasured_indicators"]

    # A one-off delivery period spanning the measurement is accepted.
    payload["period_start"], payload["period_end"] = "2026-01-15", "2026-02-10"
    response = client.post(url, payload)
    assert response.status_code == 302
    review = m.ContractPerformanceReview.objects.get()
    assert list(review.measurements.all()) == [measurement]


def test_contract_performance_review_form_rejects_month_mismatch_and_reuse(review_case, contract):
    from governance.forms import ContractPerformanceReviewForm

    inspector, reviewer, measurement = review_case
    form = ContractPerformanceReviewForm(
        data={
            "kind": "PERIODIC",
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "summary": "February",
            "gross_amount": "1000",
            "recommendation": "ACCEPT_WITH_DEDUCTION",
            "measurements": [str(measurement.pk)],
        }
    )
    # Bypass the view's queryset restriction to exercise the form's own month/reuse checks.
    form.fields["measurements"].queryset = m.IndicatorMeasurement.objects.all()
    assert not form.is_valid()
    assert "measurements" in form.errors


def test_plan_editorial_preview_shows_public_content_and_pdf():
    pub = m.Publication(
        resource_type="PLAN",
        title="Private draft title",
        draft_payload={
            "content": {
                "plan": {"presentation": "PUBLIC_CONTENT_TO_REVIEW"},
                "objectives": [{"code": "O1", "title": "Public objective"}],
            }
        },
    )
    html = render_to_string(
        "management/_publication_preview.html",
        {"publication": pub, "preview_title": "ICT plan", "preview_payload": pub.draft_payload},
    )
    assert "<h2>ICT plan</h2>" in html
    assert pub.title not in html
    assert "PUBLIC_CONTENT_TO_REVIEW" in html
    assert "Public objective" in html
    assert reverse("management:publication-plan-preview-download", args=[pub.pk]) in html


@pytest.mark.parametrize("drafts_visible", [True, False, None])
def test_plan_history_uses_explicit_publication_presentation(drafts_visible):
    publication = m.Publication(resource_type="PLAN", title="Private draft title", state="DRAFT")
    publication.display_title = "Visible plan title"
    if drafts_visible is not None:
        publication.drafts_visible = drafts_visible
    html = render_to_string("management/_planning_history.html", {"publications": [publication]})
    assert publication.display_title in html
    assert publication.title not in html
    assert (" · Draft" in html) is (drafts_visible is True)
    assert (" · Published" in html) is (drafts_visible is False)


@pytest.mark.parametrize("kind", ["instrument", "assignment", "financial", "obligation"])
def test_contract_records_can_be_corrected_and_scope_is_enforced(
    client, user_factory, contract, other_unit, kind
):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    if kind == "financial":
        grant_financial_operator(inspector, contract.unit)
    client.force_login(inspector)
    data = {
        "instrument": {
            "instrument_type": "ORIGINAL",
            "sequence": 0,
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "value": "100",
        },
        "assignment": {"role": "MANAGER", "name": "Manager", "active": "on"},
        "financial": {
            "budget_exception_reason": "Test fixture: document correction without a budget allocation.",
            "entry_type": "SETTLEMENT",
            "reference": "NF-EDIT",
            "occurred_on": "2026-01-01",
            "fiscal_year": 2026,
            "amount": "100",
        },
        "obligation": {
            "title": "Monthly delivery",
            "description": "Submit report",
            "status": "PENDING",
            "owner": inspector.pk,
        },
    }[kind]
    assert client.post(reverse(f"management:{kind}-create", args=[contract.pk]), data).status_code == 302
    model = {
        "instrument": m.ContractInstrument,
        "assignment": m.ContractAssignment,
        "financial": m.FinancialEntry,
        "obligation": m.ContractObligation,
    }[kind]
    child = model.objects.get(contract=contract)
    if kind == "obligation":
        from tests.support.planning_helpers import plan_source_execution

        plan_source_execution(child)
    changes = {
        "instrument": {"value": "90"},
        "assignment": {"active": ""},
        # A recorded entry corrects its document number; its amount is reversed, not edited.
        "financial": {"reference": "NF-FIXED", "amount": "90"},
        "obligation": {"status": "COMPLIANT", "evidence_url": "https://example.gov.br/evidence"},
    }[kind]
    url = reverse(f"management:{kind}-edit", args=[contract.pk, child.pk])
    assert url in client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert client.post(url, data | changes).status_code == 302
    child.refresh_from_db()
    if kind == "obligation":
        assert child.status == "COMPLIANT"
        assert child.evidence_url == changes["evidence_url"]
    elif kind == "assignment":
        assert child.active is False
    elif kind == "financial":
        assert (child.reference, child.amount) == ("NF-FIXED", 100)
    else:
        assert child.value == 90
    outsider = user_factory(role=Role.CONTRACT_INSPECTOR, unit=other_unit)
    if kind == "financial":
        grant_financial_operator(outsider, other_unit)
    client.force_login(outsider)
    assert client.post(url, data).status_code == 403


@pytest.mark.parametrize("outcome, state", [("cancelled", "CANCELLED"), ("replan", "RETURNED")])
@pytest.mark.parametrize("channel", ["ui", "api"])
def test_approved_change_can_be_cancelled_or_replanned(client, unit, user_factory, outcome, state, channel):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = m.ChangeAssessment.objects.create(
        external_reference="CHANGE-EXCEPTION",
        title="Update service",
        description="Update",
        unit=unit,
        owner=manager,
        requester=manager,
        change_type=reference(m.ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
        status="APPROVED",
        decision_by=reviewer,
        decision_at=timezone.now(),
        decision_notes="Approved",
    )
    client.force_login(manager)
    url = (
        reverse("management:change-close", args=[change.pk, outcome])
        if channel == "ui"
        else f"/api/v1/management/changes/{change.pk}/{'cancel' if outcome == 'cancelled' else 'replan'}/"
    )
    field = "notes" if channel == "ui" else "reason"
    assert client.post(url, {field: ""}).status_code == (302 if channel == "ui" else 400)
    change.refresh_from_db()
    assert change.status == "APPROVED"
    assert client.post(url, {field: "Window cancelled by the requester"}).status_code == (
        302 if channel == "ui" else 200
    )
    change.refresh_from_db()
    assert change.status == state
    assert change.decision_by == reviewer
    assert client.get(reverse("management:change-edit", args=[change.pk])).status_code == (
        200 if outcome == "replan" else 403
    )


def test_completed_continuity_exercise_exposes_full_result(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = m.Service.objects.create(
        name="Critical service", description="Operation", service_type="TECHNICAL", unit=unit
    )
    plan = m.ContinuityPlan.objects.create(
        code="CONT-READ",
        title="Continuity",
        unit=unit,
        service=service,
        owner=manager,
        strategy=reference(m.ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Outage",
        recovery_procedure="Restore",
        communication_plan="Communicate",
        next_review=date(2027, 1, 1),
    )
    plan_execution(continuity=plan)
    exercise = m.ContinuityExercise.objects.create(
        plan=plan,
        scheduled_for=date(2026, 1, 1),
        occurred_on=date(2026, 1, 2),
        exercise_type=reference(m.ReferenceValueKind.EXERCISE_TYPE, "TABLETOP"),
        led_by=manager,
        outcome="SUCCESS",
        findings="FULL EXERCISE FINDING",
        corrective_actions="A corrective action with more than twelve words to demonstrate the full reading up to the MARKER_end_date",
        action_due=date(2026, 1, 15),
        legacy_unplanned=True,
    )
    client.force_login(manager)
    html = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    assert exercise.findings in html
    assert exercise.corrective_actions in html
    assert "01/02/2026" in html and "01/15/2026" in html
    # The legacy row carries a short marker; one note after the table says what to do about it.
    assert '<small class="block">Before integrated planning</small>' in html
    assert html.count("plan the next exercises") == 1


@pytest.mark.parametrize("outcome", ["APPROVED", "RETURNED"])
def test_plan_submitted_before_snapshot_capture_remains_recoverable(planning_case, outcome):
    manager, approver, cycle, foundation, need, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(snapshot={}, snapshot_sha256="")
    if outcome == "RETURNED":
        manager.first_name = "Profile updated"
        manager.save(update_fields=["first_name"])
    else:
        with pytest.raises(ValidationError, match="technical evidence"):
            decide_plan_revision(revision, approver, **_decision("PRE-SNAPSHOT"))
    decide_plan_revision(revision, approver, **(_decision("PRE-SNAPSHOT") | {"outcome": "RETURNED"}))
    if outcome == "APPROVED":
        submit_plan_revision(revision, manager, approver)
        _approve_plan(revision, approver, **_decision("RESUBMITTED"))
    revision.refresh_from_db()
    assert revision.state == outcome


def test_invalid_csv_cannot_overwrite_existing_contract(user_factory, contract):
    from governance.services.imports import confirm_import, stage_csv

    actor = user_factory(role=Role.CONTRACT_MANAGER)
    original_object = contract.object
    csv = f"number;year;supplier_name;tax_id;tax_country;object;unit;start_date;end_date;value\n{contract.number};{contract.year};Supplier;11222333000181;BR;Changed object;TIC;2026-01-01;31/02/2027;one thousand\n"
    batch = stage_csv(csv.encode(), "invalid.csv", actor)
    assert batch.summary["INVALID"] == 1
    with pytest.raises(ValidationError, match="invalid lines"):
        confirm_import(batch)
    contract.refresh_from_db()
    assert contract.object == original_object


def test_plan_publication_preview_download_uses_public_artifact_and_publication_scope(
    client, planning_case, user_factory
):
    from governance.services.planning import generate_plan_artifacts
    from governance.services.publication import prepare_draft

    manager, approver, cycle, foundation, need, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("PDF-PREVIEW"))
    revision.refresh_from_db()
    generate_plan_artifacts(revision)
    RoleAssignment.objects.create(user=manager, role=Role.EDITOR, unit=None)
    publication = prepare_draft(revision.plan, manager)
    publisher = user_factory(role=Role.PUBLISHER)
    client.force_login(publisher)
    url = reverse("management:publication-plan-preview-download", args=[publication.pk])
    response = client.get(url)
    assert response.status_code == 200
    artifact = revision.artifacts.get(pk=publication.draft_payload["artifact_id"])
    with artifact.file.open("rb") as stream:
        assert b"".join(response.streaming_content) == stream.read()
    internal = revision.artifacts.get(kind="GENERATED_INTERNAL")
    publication.draft_payload.update(artifact_id=str(internal.pk), artifact_sha256=internal.sha256)
    publication.save(update_fields=["draft_payload"])
    assert client.get(url).status_code == 404
    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(url).status_code == 404
