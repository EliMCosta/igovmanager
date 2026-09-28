from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram
from compliance.services.programs import activate_baseline, schedule_baseline_controls
from compliance.services.workflow import schedule_compliance_work
from core.models import Notification, Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _active(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="SCHED", name="Scheduling", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    item.refresh_from_db()
    return manager, baseline, item


def test_activation_leaves_controls_unscheduled_until_scheduled(client, catalog_factory, user_factory, unit):
    manager, baseline, item = _active(catalog_factory, user_factory, unit)
    assert item.next_due is None
    assert schedule_compliance_work()["created"] == 0

    client.force_login(manager)
    page = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    assert page.context["unscheduled_count"] == 1
    first_due = timezone.localdate() + timedelta(days=10)
    response = client.post(
        reverse("compliance:baseline-schedule", args=[baseline.pk]),
        {"first_due": first_due.isoformat(), "spread_days": "30", "only_unscheduled": "on"},
    )
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.next_due == first_due
    assert schedule_baseline_controls(baseline, manager, first_due=first_due) == 0


def test_missing_procedure_reminder_is_weekly(catalog_factory, user_factory, unit):
    manager, baseline, item = _active(catalog_factory, user_factory, unit)
    item.tests.all().delete()
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())
    schedule_compliance_work()
    schedule_compliance_work()
    keys = list(
        Notification.objects.filter(dedup_key__startswith=f"procedure-required:{item.pk}:").values_list(
            "dedup_key", flat=True
        )
    )
    year, week, _ = timezone.localdate().isocalendar()
    assert keys == [f"procedure-required:{item.pk}:{year}-W{week}"]


def test_unit_programs_do_not_schedule_central_controls(catalog_factory, user_factory, unit):
    from compliance.models import ExecutionMode

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institutional")
    parent, _item = configured_baseline(institutional, release, control, manager, mode=ExecutionMode.CENTRAL)
    plan_execution(baseline=parent)
    activate_baseline(parent, manager)
    program = ComplianceProgram.objects.create(code="UNIT", name="Unit", unit=unit, parent=institutional)
    baseline, item = configured_baseline(
        program, release, control, manager, parent_revision=parent, mode=ExecutionMode.CENTRAL
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)

    assert schedule_baseline_controls(baseline, manager, first_due=timezone.localdate()) == 0
    item.refresh_from_db()
    assert item.next_due is None


def test_campaign_skips_controls_already_open_elsewhere(catalog_factory, user_factory, unit):
    from compliance.services.workflow import start_campaign
    from tests.support.procedure_helpers import prepare_procedures

    manager, baseline, item = _active(catalog_factory, user_factory, unit)
    prepare_procedures(baseline.program)
    today = timezone.localdate()
    start_campaign(
        program=baseline.program,
        name="First",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    )
    with pytest.raises(Exception, match=item.control.code):
        start_campaign(
            program=baseline.program,
            name="Second",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=manager,
            controls=[item],
        )
