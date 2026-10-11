"""Indicator and continuity pages say what comes next and keep their records honest (IND-04..IND-20)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.execution_models import MeasurementComputation
from governance.models import (
    ContinuityExercise,
    ContinuityPlan,
    ExerciseOutcome,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    MeasurementState,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceImprovement,
    ServiceType,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_measurement,
    return_measurement,
    submit_continuity_plan,
    submit_measurement,
)
from tests.support.client import refused_post
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution
from work.models import TERMINAL_TASK_STATUSES, Task, TaskStatus

OPEN = [status for status in TaskStatus.values if status not in TERMINAL_TASK_STATUSES]

pytestmark = pytest.mark.django_db


def _last_month():
    end = timezone.localdate().replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


def _indicator(unit, owner, **values):
    service = Service.objects.create(
        name="Portal", service_type=ServiceType.BUSINESS, description="Service", unit=unit
    )
    return PerformanceIndicator.objects.create(
        code="AVAIL",
        name="Availability",
        description="Monthly availability.",
        unit=unit,
        owner=owner,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available hours divided by planned hours.",
        **values,
    )


def _approved(indicator, measurer, approver, value, start, end, **values):
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=start,
        period_end=end,
        actual_value=value,
        measured_by=measurer,
        **values,
    )
    plan_execution(indicator=indicator)
    submit_measurement(measurement, measurer, approver)
    approve_measurement(measurement, approver)
    return measurement


def test_result_in_attention_asks_for_an_improvement_until_one_is_open(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    start, end = _last_month()
    _approved(indicator, owner, approver, Decimal("99.7"), start, end)
    client.force_login(owner)

    detail = client.get(reverse("management:indicator-detail", args=[indicator.pk]))

    next_action = detail.context["next_action"]
    assert next_action["action"] == "Last result: Attention range — open an improvement to address it"
    query = parse_qs(urlsplit(detail.context["improvement_url"]).query)
    assert query["indicator"] == [str(indicator.pk)] and query["unit"] == [str(unit.pk)]
    # The prefilled form carries the indicator.
    form = client.get(detail.context["improvement_url"]).context["form"]
    assert str(form["indicator"].value()) == str(indicator.pk)
    data = {name: form[name].value() for name in form.fields if form[name].value() not in (None, "")}
    data.update(expected_result="Back to target.", due_date=timezone.localdate() + timedelta(days=30))
    assert (
        client.post(reverse("management:service-management-create", args=["improvements"]), data).status_code
        == 302
    )
    created = ServiceImprovement.objects.get()
    assert created.indicator == indicator
    created.delete()

    improvement = ServiceImprovement.objects.create(
        source_key="manual:test",
        unit=unit,
        owner=owner,
        title="Raise availability",
        indicator=indicator,
        expected_result="Back to target.",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    detail = client.get(reverse("management:indicator-detail", args=[indicator.pk]))

    assert detail.context["next_action"]["action"] == "Record the next measurement"
    assert detail.context["next_action"]["pending"] == ["Improvement in progress: Raise availability"]
    assert detail.context["improvements"] == [improvement]
    ServiceImprovement.objects.filter(pk=improvement.pk).update(effective=True)
    verified = client.get(reverse("management:indicator-detail", args=[indicator.pk])).context["next_action"]
    assert (verified["action"], verified["pending"]) == ("Record the next measurement", [])
    html = detail.content.decode()
    assert reverse("management:planning-value-refer", args=["improvement", improvement.pk]) in html
    # Thresholds read as the target does, with the unit.
    assert "99.5 %" in html and "99.5000" not in html


def test_reviewer_sees_notes_and_source_beside_the_evidence_link(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    start, end = _last_month()
    _approved(
        indicator,
        owner,
        approver,
        Decimal("99.95"),
        start,
        end,
        evidence_url="https://monitoring.example/report",
        source_reference="Monitoring export",
        notes="Maintenance windows attached as asked.",
    )
    client.force_login(approver)

    html = client.get(reverse("management:indicator-detail", args=[indicator.pk])).content.decode()

    assert "Monitoring export" in html
    assert "Maintenance windows attached as asked." in html


def test_measurement_period_is_closed_and_follows_the_periodicity(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    plan_execution(indicator=indicator)
    client.force_login(owner)
    url = reverse("management:measurement-create", args=[indicator.pk])
    today = timezone.localdate()
    start, end = _last_month()

    future = client.post(
        url,
        {"period_start": today.replace(day=1), "period_end": today + timedelta(days=1), "actual_value": "99"},
    )
    half = client.post(
        url, {"period_start": start, "period_end": start + timedelta(days=14), "actual_value": "99"}
    )

    assert "The period cannot end after today." in future.context["form"].errors["period_end"]
    assert (
        half.context["form"]
        .errors["period_end"][0]
        .startswith("The period must match the indicator periodicity (monthly)")
    )
    # Without a contract there is no deduction to type.
    assert "deduction_amount" not in half.context["form"].fields
    assert not indicator.measurements.exists()

    earlier_end = start - timedelta(days=1)
    saved = client.post(
        url, {"period_start": earlier_end.replace(day=1), "period_end": earlier_end, "actual_value": "99"}
    )
    assert saved.status_code == 302
    # The next form proposes the closed period after the last one measured.
    form = client.get(url).context["form"]
    assert (form.initial["period_start"], form.initial["period_end"]) == (start, end)


def test_author_discards_a_draft_measurement_and_others_cannot(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    start, end = _last_month()
    draft = IndicatorMeasurement.objects.create(
        indicator=indicator, period_start=start, period_end=end, actual_value=Decimal("90"), measured_by=owner
    )
    url = reverse("management:measurement-delete", args=[draft.pk])

    assert Task.objects.filter(source_object_id=str(draft.pk), assignee=owner, status__in=OPEN).exists()

    client.force_login(other)
    assert refused_post(client.post(url))
    client.force_login(owner)
    detail = client.get(reverse("management:indicator-detail", args=[indicator.pk])).content.decode()
    assert url in detail
    client.post(url)

    assert not IndicatorMeasurement.objects.filter(pk=draft.pk).exists()
    # The author's "submit the measurement" task closes with it.
    assert not Task.objects.filter(source_object_id=str(draft.pk), status__in=OPEN).exists()

    # The API deletes through the same rule.
    api_draft = IndicatorMeasurement.objects.create(
        indicator=indicator, period_start=start, period_end=end, actual_value=Decimal("90"), measured_by=owner
    )
    assert client.delete(f"/api/v1/management/measurements/{api_draft.pk}/").status_code == 204
    assert not IndicatorMeasurement.objects.filter(pk=api_draft.pk).exists()

    # A draft other records rely on is corrected, not deleted.
    prepared = _prepared_draft(indicator, owner)
    response = client.post(reverse("management:measurement-delete", args=[prepared.pk]), follow=True)
    assert "Other records use this measurement as evidence; correct it instead of deleting it." in [
        str(message) for message in response.context["messages"]
    ]
    assert IndicatorMeasurement.objects.filter(pk=prepared.pk).exists()


def _prepared_draft(indicator, owner):
    """A draft prepared from observed executions over a window that is not a calendar month."""
    end = timezone.localdate() - timedelta(days=70)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=end - timedelta(days=9),
        period_end=end,
        actual_value=Decimal("1"),
        measured_by=owner,
    )
    MeasurementComputation.objects.create(
        measurement=measurement,
        process_key="guiding-documents",
        measure="COMPLETED",
        formula="count",
        value=Decimal("1"),
        denominator=1,
        digest="0" * 64,
    )
    return measurement


def test_editing_a_misaligned_draft_keeps_its_period(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    plan_execution(indicator=indicator)
    draft = _prepared_draft(indicator, owner)
    client.force_login(owner)
    url = reverse("management:measurement-edit", args=[indicator.pk, draft.pk])
    form = client.get(url).context["form"]
    data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
    data["notes"] = "Checked against the execution log."

    assert client.post(url, data).status_code == 302
    patched = client.patch(
        f"/api/v1/management/measurements/{draft.pk}/",
        {"notes": "Checked again."},
        content_type="application/json",
    )

    assert patched.status_code == 200, patched.content
    draft.refresh_from_db()
    assert (draft.notes, draft.period_end - draft.period_start) == ("Checked again.", timedelta(days=9))
    # Changing the period is checked as a new one.
    moved = client.patch(
        f"/api/v1/management/measurements/{draft.pk}/",
        {"period_end": (draft.period_end + timedelta(days=1)).isoformat()},
        content_type="application/json",
    )
    assert moved.status_code == 400


def test_correction_form_shows_the_return_reason(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    plan_execution(indicator=indicator)
    start, end = _last_month()
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator, period_start=start, period_end=end, actual_value=Decimal("99"), measured_by=owner
    )
    submit_measurement(measurement, owner, approver)
    return_measurement(measurement, approver, reason="Attach the maintenance windows.")
    client.force_login(owner)

    response = client.get(reverse("management:measurement-edit", args=[indicator.pk, measurement.pk]))

    assert response.context["return_notice"]["reason"] == "Attach the maintenance windows."
    assert "Attach the maintenance windows." in response.content.decode()
    assert "Target: 99.9 % (The bigger, the better)" in response.context["description"]
    assert response.context["extra_submit"]["name"] == "resubmit"

    corrected = client.post(
        reverse("management:measurement-edit", args=[indicator.pk, measurement.pk]),
        {"period_start": start, "period_end": end, "actual_value": "99.8", "resubmit": "1"},
        follow=True,
    )

    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.REVIEW and measurement.reviewer == approver
    assert measurement.actual_value == Decimal("99.8")
    assert [message.level_tag for message in corrected.context["messages"]] == ["success"]


def _plan(unit, owner):
    service = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    return ContinuityPlan.objects.create(
        code="PC-NEXT",
        title="Authentication recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )


def test_continuity_detail_says_what_is_next_and_why_review_is_required(client, unit, user_factory):
    # Editing offers the services its editor manages.
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = _plan(unit, owner)
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    client.force_login(owner)
    detail_url = reverse("management:continuity-detail", args=[plan.pk])

    assert client.get(detail_url).context["next_action"]["action"] == "Plan the next exercise"

    edit = reverse("management:continuity-edit", args=[plan.pk])
    data = {
        name: value
        for name, value in client.get(edit).context["form"].initial.items()
        if value is not None and name in client.get(edit).context["form"].fields
    }
    data["recovery_procedure"] = "Restore from the secondary site."
    data["strategy"] = plan.strategy_id
    data["owner"] = owner.pk
    data["service"] = plan.service_id
    assert client.post(edit, data).status_code == 302
    detail = client.get(detail_url)

    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    next_action = detail.context["next_action"]
    assert next_action["action"] == "Review the plan and submit it for approval again"
    assert next_action["pending"] == ["Changed after approval: Recovery procedure."]
    assert "workflow-next-action" in detail.content.decode()


def test_exercise_completion_starts_on_the_planned_day_without_a_result(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = _plan(unit, owner)
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    planned = timezone.localdate() - timedelta(days=3)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=planned,
        led_by=owner,
    )
    client.force_login(owner)

    form = client.get(reverse("management:continuity-exercise-complete", args=[exercise.pk])).context["form"]

    assert form["occurred_on"].value() == planned
    assert form["outcome"].value() == ""
    assert ExerciseOutcome.PLANNED not in dict(form.fields["outcome"].choices)
    assert form.fields["achieved_rto_hours"].description == "Target: 4 h"


def test_indicator_list_keeps_target_and_result_in_cards(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    start, end = _last_month()
    _approved(indicator, owner, approver, Decimal("99.7"), start, end)
    client.force_login(owner)

    html = client.get(reverse("management:indicator-list")).content.decode()

    assert 'class="panel ui-table-scroll operational-table"' in html
    assert 'data-label="Operational target"' in html and 'data-label="Result"' in html
    assert "99.7 %" in html and "99.7000" not in html
    assert indicator.measurements.get().state == MeasurementState.APPROVED
