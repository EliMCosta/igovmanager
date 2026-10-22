"""A production-shaped approval workload shared by regression tests and benchmarks."""

from datetime import timedelta

from core.models import GovernanceSettings
from governance import models as m
from governance.services import planning
from governance.services.planning_assurance import complete_assessment
from tests.support.planning import (
    _approved_foundation,
    _cycle,
    _decision,
    _future_year,
    _indicator,
    _revision,
    _strategic_content,
)
from tests.support.work import deferred_responsibility_sync


def _copy_record(record, **changes):
    values = {
        field.attname: getattr(record, field.attname)
        for field in record._meta.concrete_fields
        if not field.primary_key and field.name not in {"created_at", "updated_at"}
    }
    return type(record)(**(values | changes))


def approval_workload(unit, manager, approver, *, need_count=45):
    """Four macro actions, six indicators and a two-year quarterly horizon.

    Only synthetic seeding bypasses per-row signals; the measured operations use
    real services, validation, audit, PDF storage and task synchronization.
    """
    GovernanceSettings.load()
    GovernanceSettings.objects.update(currency="BRL")
    # As in planning_workspace's service actors: directory identities without a
    # local password, rather than bypassing the real MFA middleware in HTTP probes.
    for actor in (manager, approver):
        actor.set_unusable_password()
        actor.save(update_fields=["password"])
    with deferred_responsibility_sync(manager, approver):
        cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, unit=unit, suffix="PERF")
        foundation, need = _approved_foundation(cycle, manager, approver, unit)
        demands = [
            _copy_record(need.inventory_item, title=f"Performance need {index}", state="OPEN")
            for index in range(2, need_count + 1)
        ]
        m.PlanningDemand.objects.bulk_create(demands)
        needs = [
            _copy_record(need, code=f"NEC-{index:03}", inventory_item_id=demand.pk, manual_rank=index)
            for index, demand in enumerate(demands, 2)
        ]
        m.PlanningNeed.objects.bulk_create(needs)
        score = need.scores.first()
        m.PlanningNeedScore.objects.bulk_create([_copy_record(score, need_id=item.pk) for item in needs])
        alignments = list(need.institutional_alignments.all())
        m.PlanningNeedAlignment.objects.bulk_create(
            [_copy_record(alignment, need_id=item.pk) for item in needs for alignment in alignments]
        )
        revision = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, manager)
        revision.end_date = _future_year(revision.start_date, 2) - timedelta(days=1)
        revision.save()
        objectives = [_strategic_content(revision, manager, code=f"OBJ-{index:03}") for index in range(1, 5)]
        for index in (5, 6):
            indicator = _indicator(objectives[0][1].indicator, f"IND-PERF-{index}", "STRATEGIC")
            m.PlanningIndicatorCommitment.objects.create(
                plan_revision=revision,
                objective=objectives[0][0],
                indicator=indicator,
                baseline_value="99.0000",
                target_value="99.9000",
                target_date=revision.end_date,
                visibility="PUBLIC",
            )
        action = revision.planningactions.order_by("code").first()
        action.solution.needs.add(*needs)
        action.needs.add(*needs)
        for assessment in m.PlanningSolutionAssessment.objects.filter(plan_revision=revision):
            complete_assessment(manager, assessment)
        planning.submit_plan_revision(revision, manager, approver)
        planning.decide_plan_revision(
            revision, approver, **_decision("PERF-APPRAISAL"), expected_state="APPRAISAL"
        )
    revision.refresh_from_db()
    return revision
