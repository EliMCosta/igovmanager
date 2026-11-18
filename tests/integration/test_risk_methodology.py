"""Risk criteria, prioritization, responses and monitoring (Metodologia Terracap 2021; ISO 31000; COSO ERM)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from core.models import AccessRole, AuditEvent, OrganizationUnit, Role, RoleAssignment
from governance.models import (
    ActionReviewOutcome,
    ContingencyStatus,
    Criticality,
    GRCReport,
    ReferenceValueKind,
    RiskActionReview,
    RiskCategoryTolerance,
    RiskContingencyPlan,
    RiskFactor,
    RiskManagementProgram,
    RiskPolicy,
    RiskResponse,
    acceptance_problem,
    matrix_from_thresholds,
)
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks
from governance.services.responsibilities import collect_open_responsibilities
from governance.services.risks import (
    acceptance_pending,
    acceptances_awaiting_approval,
    approve_risk_acceptance,
    approve_risk_policy,
    awaits_monitoring,
    record_risk_snapshot,
    schedule_risk_reviews,
)
from tests.support.institutional_grc import pdf_upload
from tests.support.risk_governance import create_risk, reference, risk_payload
from tests.support.work import grant_work_management
from work.models import Task

# Metodologia Terracap 2021, Tabela 4: P1 × I4 is Moderate while P2 × I2 and P4 × I1 are Low.
TERRACAP = {
    **matrix_from_thresholds(5, 12, 20),
    "1,4": "MEDIUM",
}


def _policy(approver, **values):
    draft = RiskPolicy.objects.create(version=RiskPolicy.objects.count() + 10, **values)
    return draft, lambda: approve_risk_policy(draft, approver)


@pytest.mark.django_db
def test_the_matrix_assigns_levels_by_cell_and_refuses_a_falling_level():
    policy = RiskPolicy(version=50, level_matrix=TERRACAP)
    policy.full_clean()
    assert policy.level_for(1, 4) == Criticality.MEDIUM
    assert policy.level_for(2, 2) == policy.level_for(4, 1) == Criticality.LOW
    assert policy.level_for(5, 4) == Criticality.CRITICAL and policy.level_for(4, 4) == Criticality.HIGH
    falling = {**TERRACAP, "2,4": "LOW"}  # Lower than P1 × I4 next to it.
    with pytest.raises(ValidationError, match="cannot fall"):
        RiskPolicy(version=51, level_matrix=falling).full_clean()
    with pytest.raises(ValidationError, match="25 matrix cells"):
        RiskPolicy(version=52, level_matrix={"1,1": "LOW"}).full_clean()


@pytest.mark.django_db
def test_custom_high_cell_reaches_risk_list_and_owner_responsibilities(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    _, approve = _policy(owner, level_matrix=matrix_from_thresholds(2, 4, 10))
    approve()
    risk = create_risk(unit, owner, residual_probability=2, residual_impact=2)
    filtered, _ = risks.filter_risks(risks.visible_risks(owner), {"focus": "high"}, owner)
    assert filtered.filter(pk=risk.pk).exists()
    tasks = collect_open_responsibilities(owner, raw_domain="riscos")["tasks"]
    assert reverse("management:risk-detail", args=[risk.pk]) in {item["url"] for item in tasks}


@pytest.mark.django_db
def test_the_seeded_score_policy_converts_to_levels_never_looser_than_before():
    # Seed: thresholds 6/12/20, appetite 6, tolerance 12, escalation 12.
    policy = RiskPolicy.current()
    assert policy.level_matrix == matrix_from_thresholds(6, 12, 20)
    assert (policy.appetite_level, policy.capacity_level, policy.escalation_level) == (
        "LOW",
        "MEDIUM",
        "HIGH",
    )


@pytest.mark.django_db
def test_category_tolerance_bounds_acceptance_and_a_unit_entry_prevails(unit, user_factory):
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    compliance = reference(ReferenceValueKind.RISK_CATEGORY, "COMPLIANCE")
    draft, approve = _policy(
        approver, appetite_level="MEDIUM", capacity_level="HIGH", escalation_level="CRITICAL"
    )
    RiskCategoryTolerance.objects.create(policy=draft, category=compliance, max_level="LOW")
    approve()
    draft.refresh_from_db()
    # Medium residual (2 × 3): within appetite, yet beyond the organization's Compliance tolerance.
    problem = acceptance_problem(draft, 2, 3, category_id=compliance.pk, unit=unit)
    assert problem and "tolerance for this risk category (Low)" in problem
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, category=compliance, response=RiskResponse.ACCEPT)
    with pytest.raises(ValidationError, match="tolerance for this risk category"):
        record_risk_snapshot(
            risk, owner, rationale="Cheap to bear.", accepted_until=timezone.localdate() + timedelta(days=60)
        )

    # A directorate sets its own tolerance (Metodologia 6.2.5): it applies below that unit too.
    second, approve_second = _policy(
        approver, appetite_level="MEDIUM", capacity_level="HIGH", escalation_level="CRITICAL"
    )
    RiskCategoryTolerance.objects.create(policy=second, category=compliance, max_level="LOW")
    RiskCategoryTolerance.objects.create(policy=second, category=compliance, unit=unit, max_level="MEDIUM")
    approve_second()
    assert acceptance_problem(second, 2, 3, category_id=compliance.pk, unit=unit) is None
    history = record_risk_snapshot(
        risk, owner, rationale="Cheap to bear.", accepted_until=timezone.localdate() + timedelta(days=60)
    )
    posture = history.reporting_snapshot["posture"]
    assert posture["appetite_status"] == "WITHIN_APPETITE" and posture["tolerance_level"] == "MEDIUM"
    assert posture["within_tolerance"] is True and posture["tolerance_scope"] == unit.name
    # An approved policy's tolerances are frozen with it.
    with pytest.raises(ValidationError, match="immutable"):
        RiskCategoryTolerance.objects.create(policy=second, category=compliance, unit=None, max_level="HIGH")


@pytest.mark.django_db
def test_tightened_tolerance_removes_pending_acceptance_from_second_line(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER)
    child = OrganizationUnit.objects.create(code="CHILD", name="Child unit", parent=unit)
    risk = create_risk(child, owner, response=RiskResponse.ACCEPT)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Within the capacity.",
        accepted_until=timezone.localdate() + timedelta(days=60),
    )
    task = Task.objects.get(source_key=f"governance.governancerisk:{risk.pk}:grc-pending")
    assert acceptance_pending(risk)
    assert acceptances_awaiting_approval(decider, RiskPolicy.current()).filter(pk=risk.pk).exists()
    draft, approve = _policy(decider, appetite_level="LOW", capacity_level="MEDIUM", escalation_level="HIGH")
    RiskCategoryTolerance.objects.create(policy=draft, category=risk.category, max_level="MEDIUM")
    RiskCategoryTolerance.objects.create(policy=draft, category=risk.category, unit=unit, max_level="LOW")
    approve()

    assert not acceptance_pending(risk)
    assert not awaits_monitoring(risk)
    assert not acceptances_awaiting_approval(decider, RiskPolicy.current()).filter(pk=risk.pk).exists()
    with pytest.raises(ValidationError, match="does not await approval"):
        approve_risk_acceptance(risk, decider)
    risk.refresh_from_db()
    assert risk.acceptance_approved_at is None
    schedule_risk_reviews()
    task.refresh_from_db()
    assert task.status == "CANCELLED"


@pytest.mark.django_db
def test_policy_form_saves_the_matrix_the_scales_and_the_tolerances(client, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    compliance = reference(ReferenceValueKind.RISK_CATEGORY, "COMPLIANCE")
    today = timezone.localdate()
    client.force_login(author)
    page = client.get(reverse("management:risk-policy-create")).text
    assert 'name="level_matrix_1_4"' in page and 'name="probability_scale_1_label"' in page
    response = client.post(
        reverse("management:risk-policy-create"),
        {
            **{f"level_matrix_{cell.replace(',', '_')}": level for cell, level in TERRACAP.items()},
            "probability_scale_1_label": "Improvável",
            "probability_scale_1_description": "Historicamente não ocorre.",
            "probability_scale_1_percent": "10",
            **{f"probability_scale_{n}_label": "" for n in range(2, 6)},
            "impact_scale_1_label": "",
            "appetite_level": "MEDIUM",
            "capacity_level": "HIGH",
            "escalation_level": "CRITICAL",
            "review_interval_months": "6",
            "semver": "7.0.0",
            "effective_from": today.isoformat(),
            "next_review": (today + timedelta(days=365)).isoformat(),
            "tolerances-TOTAL_FORMS": "1",
            "tolerances-INITIAL_FORMS": "0",
            "tolerances-0-category": compliance.pk,
            "tolerances-0-max_level": "LOW",
            "tolerances-0-rationale": "Regulators do not tolerate it.",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    policy = RiskPolicy.objects.get(semver="7.0.0")
    assert policy.level_for(1, 4) == Criticality.MEDIUM
    assert (
        policy.scale_label("probability", 1) == "Improvável" and policy.probability_scale[0]["percent"] == 10
    )
    assert policy.scale_label("probability", 2) == "Unlikely"  # Unnamed values keep the default name.
    assert policy.category_tolerances.get().max_level == "LOW"
    api = client.get(reverse("risk-policy-detail", args=[policy.pk]))
    assert api.status_code == 200
    assert api.json()["category_tolerances"] == [
        {
            "category": str(compliance.pk),
            "category_label": str(compliance),
            "unit": None,
            "max_level": "LOW",
            "rationale": "Regulators do not tolerate it.",
        }
    ]


@pytest.mark.django_db
def test_priority_is_severity_times_weight_and_only_central_managers_set_it(client, unit, user_factory):
    central = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    local = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, local, probability=5, impact=4, priority_weight=7)
    assert risk.priority_score == 140  # Metodologia 6.3.2.
    client.force_login(local)
    assert (
        "priority_weight"
        not in client.get(reverse("management:risk-edit", args=[risk.pk])).context["form"].fields
    )
    client.force_login(central)
    form = client.get(reverse("management:risk-edit", args=[risk.pk])).context["form"]
    assert "priority_weight" in form.fields and "objectives" in form.fields
    listing = client.get(reverse("management:risk-list"), {"sort": "-priority"})
    assert listing.status_code == 200 and "140" in listing.text


@pytest.mark.django_db
def test_historical_report_uses_priority_changed_between_assessments(client, unit, user_factory, monkeypatch):
    central = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, priority_weight=3)
    risks.institutionalize(risk, central)
    record_risk_snapshot(risk, owner)
    previous_count = risk.assessments.count()
    client.force_login(central)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk, priority_weight=7)
    )
    assert response.status_code == 302
    assert risk.assessments.count() == previous_count
    today = timezone.localdate()
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=1))
    report = GRCReport(program=RiskManagementProgram.objects.get(code="RISCOS-TI"), as_of=today)
    (row,) = reports.risk_rows(report)
    assert (row["priority_weight"], row["priority_score"]) == (7, 7 * risk.inherent_score)


@pytest.mark.django_db
def test_risk_form_records_classified_causes_and_consequences(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    process = reference(ReferenceValueKind.RISK_FACTOR_TYPE, "INT_PROCESS")
    client.force_login(owner)
    response = client.post(
        reverse("management:risk-create"),
        {
            **risk_payload(unit=unit.pk, owner=owner.pk, context="Contract renewal"),
            "factors-TOTAL_FORMS": "2",
            "factors-INITIAL_FORMS": "0",
            "factors-0-role": "CAUSE",
            "factors-0-source": "INTERNAL",
            "factors-0-factor_type": process.pk,
            "factors-0-description": "No renewal calendar.",
            "factors-1-role": "CONSEQUENCE",
            "factors-1-description": "Service interruption.",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    (cause, consequence) = RiskFactor.objects.order_by("role")
    assert (cause.role, cause.source, cause.factor_type) == ("CAUSE", "INTERNAL", process)
    assert consequence.source == "" and consequence.factor_type is None
    snapshot = cause.risk.assessments.get().reporting_snapshot
    assert snapshot["context"] == "Contract renewal" and len(snapshot["factors"]) == 2


@pytest.mark.django_db
def test_actions_address_a_cause_of_their_own_risk_and_carry_their_costs(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    grant_work_management(owner, unit=unit)
    risk = create_risk(unit, owner)
    other = create_risk(unit, owner, code="R-02")
    cause = RiskFactor.objects.create(risk=risk, role="CAUSE", source="INTERNAL", description="No backup.")
    foreign = RiskFactor.objects.create(risk=other, role="CAUSE", source="INTERNAL", description="Other.")
    due = timezone.localdate() + timedelta(days=20)
    with pytest.raises(ValidationError, match="cause or consequence of this risk"):
        risks.add_treatment_task(
            risk, owner, title="Back up", description="", assignee=owner, due_date=due, addresses=foreign
        )
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Back up",
        description="",
        assignee=owner,
        due_date=due,
        addresses=cause,
        rationale="Recover data",
        approach="Nightly job",
        location="Data center",
        deliverable="Restore test report",
        planned_cost=Decimal("1500"),
    )
    action = task.risk_treatment_action
    assert action.addresses == cause and action.deliverable == "Restore test report"

    plan = risks.save_contingency_plan(
        risk,
        owner,
        RiskContingencyPlan(
            title="Restore from the offsite copy",
            trigger="Primary storage lost",
            actions="Restore, validate, reopen the service.",
            owner=owner,
            reserved_amount=Decimal("5000"),
        ),
    )
    with pytest.raises(ValidationError, match="Describe the event"):
        risks.activate_contingency(plan, owner, notes=" ")
    risks.activate_contingency(plan, owner, notes="Storage failure on the 3rd.")
    risks.close_contingency(plan, owner, used_amount=Decimal("3200"))
    plan.refresh_from_db()
    assert plan.status == ContingencyStatus.CLOSED and plan.activated_by == owner
    assert AuditEvent.objects.filter(
        action="WORKFLOW_RISK_CONTINGENCY_ACTIVATED", object_id=str(risk.pk)
    ).exists()
    assert risks.risk_costs(risk) == {
        "response_planned": Decimal("1500"),
        "response_actual": None,
        "contingency_reserved": Decimal("5000"),
        "contingency_used": Decimal("3200"),
    }


@pytest.mark.django_db
def test_second_line_reviews_an_action_and_renegotiates_its_deadline(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    grant_work_management(owner, unit=unit)
    local = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Patch",
        description="",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=1),
    )
    action = task.risk_treatment_action
    type(task).objects.filter(pk=task.pk).update(due_date=timezone.localdate() - timedelta(days=3))
    action.refresh_from_db()
    assert risks.suggested_review_outcome(action) == ActionReviewOutcome.NOT_DELIVERED
    period_end = risks.quarter_bounds(timezone.localdate())[1]
    with pytest.raises(PermissionDenied):  # Only organizational risk management reviews.
        risks.review_treatment_action(action, local, period_end=period_end, outcome="IN_PROGRESS")
    with pytest.raises(ValidationError, match="needs its evidence"):
        risks.review_treatment_action(action, owner, period_end=period_end, outcome="DELIVERED")
    new_due = timezone.localdate() + timedelta(days=45)
    review = risks.review_treatment_action(
        action,
        owner,
        period_end=period_end,
        outcome="NOT_DELIVERED",
        evidence_url="https://example.org/action-review",
        process_reference="00111-00000001/2026-11",
        new_due_date=new_due,
        actual_cost=Decimal("200"),
    )
    task.refresh_from_db()
    action.refresh_from_db()
    assert task.due_date == new_due and action.actual_cost == Decimal("200")
    with pytest.raises(ValidationError, match="kept as recorded"):
        review.notes = "Changed"
        review.save()
    delivered = risks.review_treatment_action(
        action, owner, period_end=period_end, outcome="DELIVERED", evidence=pdf_upload()
    )
    assert delivered.evidence_sha256 and RiskActionReview.objects.filter(action=action).count() == 2
    risks.review_treatment_action(
        action,
        owner,
        period_end=period_end - timedelta(days=90),
        outcome="IN_PROGRESS",
        actual_cost=Decimal("100"),
    )
    assert risks.risk_costs(risk)["response_actual"] == Decimal("200")
    client.force_login(owner)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    assert "Review this action for the period" in page and "Contingency plans" in page
    url = reverse("management:risk-action-review-evidence", args=[delivered.pk])
    assert url in page and "https://example.org/action-review" in page
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Disposition"] == 'attachment; filename="decision.pdf"'
    assert response["X-Content-Type-Options"] == "nosniff"
    assert b"".join(response.streaming_content).startswith(b"%PDF")
    assert AuditEvent.objects.filter(
        action="DOWNLOAD", object_type="governance.riskactionreview", object_id=str(delivered.pk)
    ).exists()
    editor = user_factory(role=None)
    editor_role = AccessRole.objects.create(code="RISK_EDITOR", name="Risk editor")
    editor_role.capabilities.set(["governance.strategy.read", "governance.strategy.update"])
    RoleAssignment.objects.create(user=editor, role=editor_role, unit=unit)
    client.force_login(editor)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert page.context["can_record"]
    assert url not in page.text and "https://example.org/action-review" not in page.text
    assert client.get(url).status_code == 403
    client.force_login(user_factory(role=Role.AUDITOR))
    reader_page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert reader_page.status_code == 200
    assert "Delivered" in reader_page.text
    assert url not in reader_page.text and "https://example.org/action-review" not in reader_page.text
    assert client.get(url).status_code == 403


@pytest.mark.django_db
def test_quarterly_reminder_skips_cancelled_and_previously_completed_actions(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(owner, unit=unit)
    risk = create_risk(unit, owner)
    today = timezone.localdate()
    start, end = risks.quarter_bounds(today)
    for status, closing_day in [("CANCELLED", start), ("DONE", start - timedelta(days=1)), ("DONE", end)]:
        task = risks.add_treatment_task(
            risk, owner, title=status, description="", assignee=owner, due_date=today
        )
        closed_at = timezone.make_aware(timezone.datetime.combine(closing_day, timezone.datetime.min.time()))
        Task.objects.filter(pk=task.pk).update(status=status, closed_at=closed_at)
        risk.treatment_actions.filter(task=task).update(created_at=closed_at - timedelta(days=2))
    assert risks.remind_action_reviews(end + timedelta(days=1)) == 1


@pytest.mark.django_db
def test_a_validated_risk_report_is_homologated_by_a_returned_deliberation(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    risk = create_risk(unit, manager, priority_weight=5)
    risks.institutionalize(risk, manager)
    today = timezone.localdate()
    report = GRCReport.objects.create(
        program=RiskManagementProgram.objects.get(code="RISCOS-TI"),
        period_start=today.replace(day=1),
        period_end=today,
        as_of=today,
        due_date=today + timedelta(days=15),
        created_by=manager,
        columns=[*reports.DEFAULT_COLUMNS, "priority_score", "appetite_status", "tolerance"],
    )
    (row,) = reports.risk_rows(report)
    assert row["priority_score"] == risk.inherent_score * 5
    assert str(row["appetite_status"]) == "Above appetite, within capacity"  # Medium against a Low appetite.
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    report = reports.submit_report(report, manager, reviewer)
    report = reports.review_report(report, reviewer, approve=True)
    deliberated_on = today - timedelta(days=45)
    sent = reports.record_correspondence(
        report,
        manager,
        direction="SENT",
        authority="DIRET",
        reference="SEI-1",
        occurred_on=deliberated_on - timedelta(days=1),
    )
    with pytest.raises(ValidationError, match="deliberation document"):
        reports.homologate_report(report, manager, sent)
    returned = reports.record_correspondence(
        report,
        manager,
        direction="RECEIVED",
        authority="DIRET",
        reference="Decision 12/2026",
        occurred_on=deliberated_on,
        document=pdf_upload(),
    )
    reports.homologate_report(report, manager, returned)
    report.refresh_from_db()
    assert report.homologation == returned and report.state == "VALIDATED"
    with pytest.raises(ValidationError, match="already homologated"):
        reports.homologate_report(report, manager, returned)
    detail = reverse("management:grc-report-detail", args=[report.pk])
    download = reverse("management:grc-correspondence-download", args=[returned.pk])
    client.force_login(manager)
    page = client.get(detail)
    assert page.status_code == 200
    date_display = date_format(deliberated_on, "SHORT_DATE_FORMAT")
    assert f"Homologated by DIRET (Decision 12/2026) on {date_display}." in page.text
    assert client.get(download).status_code == 200
    for role in (Role.AUDITOR, Role.VIEWER):
        client.force_login(user_factory(role=role))
        page = client.get(detail)
        assert page.status_code == 200
        assert "Homologation recorded." in page.text
        assert "Decision 12/2026" not in page.text and "DIRET" not in page.text
        assert date_display not in page.text
        assert client.get(download).status_code == 403
