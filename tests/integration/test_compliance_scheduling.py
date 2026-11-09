from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic

import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    CampaignStatus,
    ComplianceProgram,
    ControlAssessment,
    ExceptionStatus,
    ProgramControl,
)
from compliance.services.programs import activate_baseline, schedule_baseline_controls
from compliance.services.workflow import request_exception, schedule_compliance_work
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


def test_recurrence_without_tests_is_idempotent(catalog_factory, user_factory, unit):
    manager, baseline, item = _active(catalog_factory, user_factory, unit)
    item.tests.all().delete()
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())
    assert schedule_compliance_work()["created"] == 1
    assert schedule_compliance_work()["created"] == 0
    assessment = ControlAssessment.objects.get(program_control=item)
    assert assessment.executor_id == manager.pk
    assert not assessment.test_runs.exists()
    assert Notification.objects.filter(dedup_key=f"compliance-due:{assessment.pk}").count() == 1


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


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_recurrence_and_exception_request_do_not_deadlock(catalog_factory, user_factory, unit):
    from tests.support.procedure_helpers import prepare_procedures

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST-LOCK", name="Institutional")
    parent, _ = configured_baseline(institutional, release, control, manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, manager)
    program = ComplianceProgram.objects.create(code="UNIT-LOCK", name="Unit", unit=unit, parent=institutional)
    baseline, item = configured_baseline(program, release, control, manager, parent_revision=parent)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    assert item.inherited
    ProgramControl.objects.filter(pk=item.pk).update(next_due=timezone.localdate())

    control_locked, resume_scheduler = Event(), Event()
    requester_pid = Future()

    def pause_after_control_lock(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if 'FOR UPDATE OF "compliance_programcontrol"' in sql and not control_locked.is_set():
            control_locked.set()
            assert resume_scheduler.wait(10), "The scheduler was not resumed."
        return result

    def schedule():
        close_old_connections()
        try:
            with transaction.atomic(), connection.execute_wrapper(pause_after_control_lock):
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '5s'")
                return schedule_compliance_work()
        finally:
            connections.close_all()

    def request():
        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '5s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    requester_pid.set_result(cursor.fetchone()[0])
                return request_exception(
                    item,
                    manager,
                    justification="Legacy implementation",
                    compensating_controls="Manual review",
                    valid_until=timezone.localdate() + timedelta(days=30),
                )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        scheduled = workers.submit(schedule)
        try:
            assert control_locked.wait(10), "The scheduler never locked the control."
            requested = workers.submit(request)
            pid = requester_pid.result(timeout=5)
            deadline = monotonic() + 3
            # Wait for a real database lock wait. With the old order the requester holds
            # audit and waits on the control; now it waits on the graph the scheduler took first.
            while monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [pid])
                    if cursor.fetchone() == ("Lock",):
                        break
                resume_scheduler.wait(0.01)
            else:
                pytest.fail("The exception request never overlapped the scheduler's locks.")
        finally:
            resume_scheduler.set()
        assert scheduled.result(timeout=10)["created"] == 1
        assert requested.result(timeout=10).status == ExceptionStatus.REQUESTED

    assert (
        ControlAssessment.objects.filter(
            campaign__program=program, campaign__status=CampaignStatus.ACTIVE, program_control=item
        ).count()
        == 1
    )
    assert item.exceptions.filter(status=ExceptionStatus.REQUESTED).count() == 1
