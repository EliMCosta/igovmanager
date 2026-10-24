"""Initial partial periods, contextual planning hand-offs and renewal evidence."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.forms import IndicatorMeasurementForm
from governance.models import IndicatorMeasurement, PlanningCoverageRequest
from governance.services.risk_planning import coverage_requests_to_answer, request_planning_coverage
from tests.integration.test_indicator_continuity_clarity import _indicator

pytestmark = pytest.mark.django_db


def partial(indicator, actor, **changes):
    end = timezone.localdate() - timedelta(days=35)
    return IndicatorMeasurement(
        indicator=indicator,
        measured_by=actor,
        period_start=end - timedelta(days=6),
        period_end=end,
        actual_value=Decimal("99"),
        initial_partial=True,
        partial_reason="Service began during the month.",
        **changes,
    )


def test_first_partial_keeps_cadence_and_next_period_full(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, actor)
    item = partial(indicator, actor)
    item.save()
    indicator.refresh_from_db()
    assert indicator.periodicity == "MONTHLY"
    form = IndicatorMeasurementForm(indicator=indicator)
    assert form.initial["period_start"] == item.period_end + timedelta(days=1)
    assert form.initial["period_end"] > form.initial["period_start"] + timedelta(days=26)
    second = partial(indicator, actor)
    second.period_start = item.period_end + timedelta(days=1)
    second.period_end = second.period_start + timedelta(days=5)
    with pytest.raises(ValidationError, match="Only the first"):
        second.save()
    item.notes = "Clarified source"
    item.save()  # editing the same first measurement remains valid


@pytest.mark.parametrize("case", ["reason", "future", "complete", "on_demand", "before_initial"])
def test_partial_period_cannot_bypass_period_rules(unit, user_factory, case):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, actor)
    item = partial(indicator, actor)
    if case == "reason":
        item.partial_reason = " "
    elif case == "future":
        item.period_end = timezone.localdate() + timedelta(days=1)
    elif case == "complete":
        item.period_end = item.period_start + timedelta(days=60)
    elif case == "on_demand":
        indicator.periodicity = "ON_DEMAND"
        indicator.save()
    else:
        item.save()
        item = IndicatorMeasurement(
            indicator=indicator,
            measured_by=actor,
            period_start=item.period_start - timedelta(days=31),
            period_end=item.period_start - timedelta(days=1),
            actual_value=Decimal("99"),
        )
    with pytest.raises(ValidationError):
        item.save()


def test_indicator_adjustment_is_scoped_idempotent_and_tracked(client, planning_case, unit, user_factory):
    manager, _, _, _, _, _, _ = planning_case
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.VIEWER, unit=unit)
    indicator = _indicator(unit, actor)
    with pytest.raises(PermissionDenied):
        request_planning_coverage(outsider, indicator=indicator, reason="Not authorized")
    first, recipients, created = request_planning_coverage(
        actor, indicator=indicator, reason="Link the service outcome"
    )
    same, _, created_again = request_planning_coverage(actor, indicator=indicator, reason="Repeat")
    assert created and not created_again and same.pk == first.pk
    assert first.reason == "Link the service outcome" and manager in recipients
    assert coverage_requests_to_answer(manager).filter(pk=first.pk).exists()
    client.force_login(actor)
    page = client.get(reverse("management:indicator-detail", args=[indicator.pk]))
    assert page.status_code == 200 and b"Link the service outcome" in page.content
    client.force_login(outsider)
    assert (
        client.post(
            reverse("management:indicator-planning-request", args=[indicator.pk]), {"reason": "Denied"}
        ).status_code
        == 403
    )
    assert PlanningCoverageRequest.objects.filter(indicator=indicator).count() == 1


def test_partial_form_requires_explicit_option(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, actor)
    item = partial(indicator, actor)
    data = {
        "period_start": item.period_start,
        "period_end": item.period_end,
        "actual_value": "99",
        "partial_reason": item.partial_reason,
    }
    assert not IndicatorMeasurementForm(data, indicator=indicator).is_valid()
    data["initial_partial"] = True
    form = IndicatorMeasurementForm(data, indicator=indicator)
    assert form.is_valid(), form.errors


def test_renewal_context_reuses_authorized_evidence(client, tmp_path, settings, unit, user_factory):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from governance.models import Contract, Supplier
    from tests.support.bpms import run_jobs
    from tests.support.builtin import builtin
    from work import flows
    from work.services import add_attachment, share_attachment

    settings.PRIVATE_MEDIA_ROOT = tmp_path
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    builtin(unit, user_factory(role=None))
    contract = Contract.objects.create(
        number="REUSE",
        year=2026,
        object="Support",
        unit=unit,
        supplier=Supplier.objects.create(legal_name="Supplier"),
    )
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    run = flows.start_run(actor=actor, flow_type_code="contract-renewal", subject=contract)
    run_jobs()
    tasks = [step.task for step in flows.RunView(run).steps if step.task]
    source, target = tasks[:2]
    attachment = add_attachment(
        actor=actor, task=source, upload=SimpleUploadedFile("renewal.txt", b"Renewal evidence")
    )
    panel = flows.renewal_task_context(target, actor)
    assert panel["contract"] == contract and panel["can_reuse"]
    assert list(panel["evidence"]) == [attachment]
    shared = share_attachment(actor=actor, attachment=attachment, target_task=target)
    assert shared.sha256 == attachment.sha256 and shared.task == target
    client.force_login(actor)
    page = client.get(reverse("management:task-detail", args=[target.pk]))
    assert page.status_code == 200 and b"Renewal evidence and hand-offs" in page.content
    outsider = user_factory(role=Role.VIEWER, unit=None)
    assert (
        client.post(
            reverse("management:task-attachment-share", args=[source.pk, attachment.pk]),
            {"target_task": str(target.pk)},
        ).status_code
        == 302
    )
    client.force_login(outsider)
    assert client.post(
        reverse("management:task-attachment-share", args=[source.pk, attachment.pk]),
        {"target_task": str(target.pk)},
    ).status_code in {403, 404}


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_first_partial_measurements_are_serialized(unit, user_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, actor)
    barrier = Barrier(2)

    def save(offset):
        item = partial(indicator, actor)
        item.period_start += timedelta(days=offset)
        item.period_end += timedelta(days=offset)
        try:
            barrier.wait(timeout=10)
            item.save()
            return "created"
        except ValidationError:
            return "refused"
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [0, 8]))
    assert sorted(results) == ["created", "refused"]
    assert indicator.measurements.filter(initial_partial=True).count() == 1


def test_renewal_preserves_future_step_assignment(unit, user_factory):
    from governance.models import Contract, Supplier
    from tests.support.bpms import run_jobs
    from tests.support.builtin import builtin
    from work import flows
    from work.services import assign_task, transition_task

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    signer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    builtin(unit, user_factory(role=None))
    contract = Contract.objects.create(
        number="FUTURE",
        year=2026,
        object="Support",
        unit=unit,
        supplier=Supplier.objects.create(legal_name="Supplier"),
    )
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=90), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    run = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract)
    run_jobs()
    tasks = [step.task for step in flows.RunView(run).steps if step.task]
    assert len(tasks) == 5
    assign_task(actor=manager, task=tasks[3], assignee=reviewer, reason="Legal review")
    assign_task(actor=manager, task=tasks[4], assignee=signer, reason="Signatory")
    for task, actor in zip(tasks, [manager, manager, manager, reviewer, signer], strict=True):
        task.refresh_from_db()
        assert task.assignee_id == actor.pk
        transition_task(actor=actor, task=task, action="done", justification="Reviewed evidence")
        run_jobs()
    tasks[-1].refresh_from_db()
    assert tasks[-1].status == "DONE"


@pytest.mark.parametrize(
    ("state", "days", "status", "expected"),
    [
        ("DRAFT", 1, "APPROVED", "awaiting baseline activation"),
        ("ACTIVE", 1, "APPROVED", "in effect"),
        ("ACTIVE", -1, "APPROVED", "expired; no longer in effect"),
        ("SUPERSEDED", 1, "APPROVED", "baseline is not active"),
        ("ACTIVE", 1, "REVOKED", "Repealed"),
    ],
)
def test_exception_effect_label_follows_date_and_baseline(state, days, status, expected):
    from compliance.models import BaselineRevision, ControlException, ProgramControl

    control = ProgramControl(baseline=BaselineRevision(state=state), classification="DSR")
    exception = ControlException(
        program_control=control, status=status, valid_until=timezone.localdate() + timedelta(days=days)
    )
    assert expected in exception.effect_label
