"""Operate services, changes and releases (GOVTIC-3.2, 3.3) observed from their audited operations."""

from collections import Counter
from decimal import Decimal

import pytest
from django.utils import timezone

from governance import models as m
from governance.models import OperationalEvent, ProcessExecution
from governance.service_management_models import ChangePolicy, ServiceImprovement
from governance.services import planning_assurance as assurance
from governance.services import process_execution as monitoring
from governance.services import service_management as services
from governance.services.oversight import assess_change, close_change, decide_change, return_change
from governance.services.releases import (
    accept_stage,
    approve_release,
    confirm_baseline,
    replan_release,
    start_execution,
)
from tests.support import releases as release_fixtures
from tests.support.governance_oversight import join_change_board
from tests.support.planning_value import investment
from tests.support.planning_workspace import planning_case as _planning_case

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup
planning_case = _planning_case

pytestmark = pytest.mark.django_db


def _counted(process_key):
    rows = OperationalEvent.objects.filter(process_key=process_key)
    return Counter(rows.values_list("task_key", flat=True)), set(rows.values_list("unit_id", flat=True))


def test_service_practices_count_policy_definition_use_review_and_revocation(release_setup, unit):
    s = release_setup
    policy = release_fixtures.make_policy(s, unit, mode="AUTOMATIC")
    change = release_fixtures.make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup hash",
        test_evidence="Passing health check",
    )
    services.authorize_standard(actor=s["actor"], change=change)
    fields = ("title", "unit", "owner", "code", "valid_from", "valid_until", "max_risk_score")
    fields += (
        "max_duration_minutes",
        "max_uses",
        "preconditions",
        "test_plan",
        "rollback_plan",
        "review_due",
    )
    ChangePolicy.objects.create(revision=2, **{name: getattr(policy, name) for name in fields})
    services.revoke_policy(actor=s["reviewer"], record=policy, notes="Superseded by revision 2")

    tasks, units = _counted("service-practices")
    assert tasks == {
        "service-practices-prepare-1": 1,
        "service-practices-approve-1": 1,
        "service-practices-operate-1": 1,
        "service-practices-review-1": 1,
        "service-practices-revoke-revoke": 1,
    }
    assert units == {unit.pk}


def test_service_levels_count_observations_by_source_with_imports_apart(release_setup, unit):
    s = release_setup
    agreement = release_fixtures.make_agreement(s, unit)
    values = release_fixtures.observation_values(s, unit, agreement)
    services.ingest_observation(actor=s["actor"], values=values)  # response past its target: a breach
    services.ingest_observation(
        actor=s["actor"],
        values={**values, "source": "GLPI:1", "external_id": "Ticket:7", "response_minutes": 10},
    )
    complete = {"quality": "COMPLETE", "availability": Decimal("99.90"), "resolution_minutes": 60}
    services.ingest_observation(
        actor=s["actor"], values={**values, **complete, "external_id": "event-2", "response_minutes": 10}
    )

    tasks, units = _counted("service-levels")
    assert tasks == {
        "service-levels-agreement-1": 1,
        "service-levels-approve-1": 1,
        "service-levels-observe-manual": 2,
        "service-levels-observe-import": 1,
        "service-levels-observe-project": 1,
        "service-levels-observe-breach": 1,
    }
    assert units == {unit.pk}


def test_service_handover_counts_preparation_and_acceptance(planning_case):
    from governance.services import architecture as arch

    manager = planning_case[0]
    _, _, transition, *_ = investment(planning_case)
    arch.realize(manager, transition, "IT validated the implemented institutional process")
    action = planning_case[-1]
    handover = assurance.save_handover(
        manager,
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": manager,
            "support": "Service owner",
            "knowledge": "Operating procedure",
            "service_levels": "Agreed turnaround",
            "monitoring": "Monthly approved measurement",
            "recovery": "Manual procedure",
            "acceptance": "Business owner accepted delivery",
        },
    )
    assurance.accept_handover(manager, handover)

    tasks, units = _counted("service-handover")
    assert tasks == {"service-handover-prepare-1": 1, "service-handover-accept-1": 1}
    action.refresh_from_db()
    assert units == {action.execution_unit_id}


def test_configuration_drift_is_counted_through_reconciliation_and_verification(release_setup, unit):
    from governance.release_models import DeploymentState

    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Installed baseline")
    deployment = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    values = dict(
        title="Observed environment",
        unit=unit,
        owner=s["actor"],
        deployment=deployment,
        observed_at=timezone.now(),
        source="inventory",
        external_id="scan-1",
        evidence="Signed inventory scan",
    )
    services.observe_configuration(actor=s["actor"], values={**values, "observed_version": s["old"]})
    drift = services.observe_configuration(
        actor=s["actor"], values={**values, "observed_version": s["new"], "external_id": "scan-2"}
    )
    item = ServiceImprovement.objects.get(source_key=f"configuration:{drift.pk}")
    services.start_treatment(actor=s["actor"], record=item)
    services.record_improvement_action(actor=s["actor"], record=item, notes="Reinstalled the baseline")
    services.verify_record(actor=s["reviewer"], record=item, notes="Scan matches the baseline")

    tasks, units = _counted("configuration-verification")
    assert tasks == {
        "configuration-verification-observe-1": 2,
        "configuration-verification-compare-1": 2,
        "configuration-verification-refer-1": 1,
        "configuration-verification-follow-1": 2,
        "configuration-verification-verify-verify": 1,
    }
    assert units == {unit.pk}


def test_change_is_observed_from_preparation_through_return_to_its_outcome(release_setup, unit):
    s = release_setup
    actor, reviewer = s["actor"], s["reviewer"]
    change = release_fixtures.make_change(s, unit)
    join_change_board(unit, reviewer)
    change = assess_change(change, actor, reviewer)
    change = return_change(change, reviewer, reason="Missing rollback test")
    change = assess_change(change, actor, reviewer)
    change = decide_change(change, reviewer, approve=True, notes="Scope approved")
    close_change(change, actor, outcome="FAILED", notes="Rolled back in the window")

    execution = ProcessExecution.objects.get(process_key="change-control", subject_id=str(change.pk))
    assert (execution.state, execution.outcome, execution.path) == ("COMPLETED", "FAILED", "close")
    assert (execution.coverage, execution.rework_count, execution.unit_id) == ("FULL", 1, unit.pk)
    assert list(execution.occurrences.values_list("activity", "responsible_id")) == [
        ("prepare", actor.pk),
        ("review", reviewer.pk),
        ("prepare", actor.pk),
        ("review", reviewer.pk),
        ("execute", actor.pk),
    ]
    monitoring.reconcile()
    execution.refresh_from_db()
    assert execution.divergence == ""


def test_release_is_observed_through_replanning_and_reopens_after_completion(release_setup):
    from tests.support.planning_helpers import plan_source_execution

    s = release_setup
    actor, release = s["actor"], s["release"]
    confirm_baseline(actor=actor, target=s["target"], version=s["old"], notes="Inventory")
    approve_release(actor=actor, release=release)
    replan_release(actor=actor, release=release, notes="Move the window")
    plan_source_execution(release)
    approve_release(actor=actor, release=release)
    release_fixtures.callback(release_fixtures.dispatch(start_execution(actor=actor, stage=s["stage"])))
    accept_stage(actor=actor, stage=s["stage"], notes="Accepted")
    start_execution(actor=actor, stage=s["stage"], action="ROLLBACK", notes="Roll back")

    first, second = ProcessExecution.objects.filter(
        process_key="release-delivery", subject_id=str(release.pk)
    ).order_by("cycle")
    assert (first.state, first.outcome, first.path, first.rework_count) == (
        "COMPLETED",
        "COMPLETED",
        "accept",
        1,
    )
    assert list(first.occurrences.values_list("activity", "responsible_id")) == [
        ("plan", actor.pk),
        ("execute", actor.pk),
        ("plan", actor.pk),
        ("execute", actor.pk),
    ]
    # A new operation on a completed release reopens it as a linked execution.
    assert (second.state, second.cycle, second.predecessor_id) == ("RUNNING", 2, first.pk)
    monitoring.reconcile()
    second.refresh_from_db()
    assert second.divergence == ""
