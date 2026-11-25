from datetime import datetime, timedelta
from types import SimpleNamespace

from django.utils import timezone

from governance import process_reference as reference
from governance.services import process_execution as monitoring
from governance.services.instrumentations.base import Fact, StateFlow
from governance.services.instrumentations.govern import GOVERNANCE_DECISIONS
from governance.services.instrumentations.monitor import MEASUREMENT_APPROVAL
from governance.services.instrumentations.plan import PLANNING_FOUNDATION

T0 = timezone.make_aware(datetime(2026, 3, 2, 9))


def event(pk, code, hours, *, responsible=None, corrects=None):
    return SimpleNamespace(
        pk=pk,
        code=code,
        occurred_at=T0 + timedelta(hours=hours),
        responsible_id=responsible,
        corrects_id=corrects,
    )


def replay(*events, process=monitoring.PLANS):
    return monitoring.replay(list(events), process.steps)


def test_plan_path_with_appraisal_return_and_withdrawal():
    result = replay(
        event(1, "STARTED", 0),
        event(2, "SUBMITTED", 10, responsible=7),
        event(3, "APPRAISAL_RETURNED", 20),
        event(4, "SUBMITTED", 30, responsible=7),
        event(5, "APPRAISAL_APPROVED", 40, responsible=8),
        event(6, "WITHDRAWN", 45),
        event(7, "SUBMITTED", 50, responsible=7),
        event(8, "APPRAISAL_APPROVED", 60, responsible=8),
        event(9, "REASSIGNED", 61, responsible=9),
        event(10, "APPROVED", 70),
    )
    assert (result["state"], result["outcome"], result["path"]) == ("COMPLETED", "APPROVED", "review")
    assert (result["rework_count"], result["withdrawal_count"]) == (1, 1)
    assert result["ended_at"] - result["started_at"] == timedelta(hours=70)
    visits = [(o["activity"], o["attempt"]) for o in result["occurrences"]]
    assert visits == [
        ("prepare", 1),
        ("appraise", 1),
        ("prepare", 2),
        ("appraise", 2),
        ("review", 1),
        ("prepare", 3),
        ("appraise", 3),
        ("review", 2),
    ]
    assert result["occurrences"][-1]["responsible_id"] == 9
    assert all(o["exited_at"] for o in result["occurrences"])


def test_reused_approval_skips_deliberation():
    result = replay(event(1, "STARTED", 0), event(2, "CARRIED", 5))
    assert (result["state"], result["path"]) == ("COMPLETED", "reuse")
    assert [o["activity"] for o in result["occurrences"]] == ["prepare"]


def test_late_events_are_ordered_by_occurrence_and_corrections_replace_originals():
    shuffled = replay(event(3, "APPROVED", 20), event(1, "STARTED", 0), event(2, "SUBMITTED", 10))
    assert shuffled["state"] == "COMPLETED" and shuffled["coverage"] == "FULL"
    corrected = replay(
        event(1, "STARTED", 0),
        event(2, "SUBMITTED", 10),
        event(3, "APPROVED", 20),
        event(4, "STARTED", -24, corrects=1),
        process=monitoring.GUIDING_DOCUMENTS,
    )
    assert corrected["ended_at"] - corrected["started_at"] == timedelta(hours=44)


def test_partial_history_has_no_invented_start_and_facts_after_the_end_do_not_reopen():
    partial = replay(
        event(1, "SUBMITTED", 0),
        event(2, "APPROVED", 5),
        event(3, "REVOKED", 9),
        process=monitoring.GUIDING_DOCUMENTS,
    )
    assert (partial["coverage"], partial["started_at"], partial["state"]) == ("PARTIAL", None, "COMPLETED")
    cancelled = replay(event(1, "STARTED", 0), event(2, "CANCELLED", 1), event(3, "SUBMITTED", 2))
    assert cancelled["state"] == "CANCELLED"
    assert [o["activity"] for o in cancelled["occurrences"]] == ["prepare"]
    assert replay()["coverage"] == "PARTIAL"


def test_percentile_uses_linear_interpolation_and_none_without_data():
    assert monitoring.percentile([], 0.9) is None
    assert monitoring.percentile([4], 0.9) == 4
    assert monitoring.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert monitoring.percentile([10, 1, 2, 3, 4, 5, 6, 7, 8, 9], 0.9) == 9.1


def test_mapped_activities_exist_in_the_catalog_diagrams():
    """Overlay and definitions rely on this correspondence between events and BPMN elements."""
    for key, instrumentation in monitoring.BY_PROCESS.items():
        if getattr(instrumentation, "volume", False):
            tasks = {
                task["key"]
                for activity in reference.children(key)
                for task in reference.children(activity["key"])
            }
            assert {tally.task for tally in instrumentation.tallies} <= tasks, key
            continue
        nodes = {node["id"]: node for node in reference.get(key)["nodes"]}
        xml = reference.diagram(key)
        for step in instrumentation.steps.values():
            if step.to:
                assert step.to in nodes, (key, step.to)
                assert f'id="{monitoring.element_id(nodes[step.to])}"' in xml, (key, step.to)


def test_state_flows_map_every_stored_state():
    """An unmapped state would leave executions waiting in no activity; reconciliation would flag them all."""
    for flow in monitoring.REGISTRY:
        if not isinstance(flow, StateFlow):
            continue
        mapped = {*flow.activities, *flow.ends, *flow.ignored, *flow.beyond}
        assert set(flow.state_labels()) == mapped, flow.process_key
        assert flow.start <= set(flow.activities), flow.process_key


def audited(action, before=None, after=None):
    return SimpleNamespace(action=action, before=before or {}, after=after or {})


def test_state_flow_reads_transitions_from_snapshots():
    flow = MEASUREMENT_APPROVAL
    individual = {"source_monitoring_period": None, "measured_by": 3, "reviewer": None}
    assert flow.classify(audited("CREATE", after={**individual, "state": "DRAFT"})) == Fact("START_DRAFT", 3)
    planning = {**individual, "source_monitoring_period": "p1", "state": "DRAFT"}
    assert flow.classify(audited("CREATE", after=planning)) is None
    submitted = flow.classify(
        audited("UPDATE", {**individual, "state": "DRAFT"}, {**individual, "state": "REVIEW", "reviewer": 8})
    )
    assert submitted == Fact("REVIEW", 8)
    returned = flow.classify(
        audited("UPDATE", {**individual, "state": "REVIEW"}, {**individual, "state": "RETURNED"})
    )
    assert returned.code == "RETURNED" and flow.steps["RETURNED"].rework
    # RETURNED and DRAFT wait in the same activity: editing a returned draft is not a new stay.
    assert (
        flow.classify(
            audited("UPDATE", {**individual, "state": "RETURNED"}, {**individual, "state": "DRAFT"})
        )
        is None
    )
    in_review = {**individual, "state": "REVIEW"}
    reassigned = flow.classify(audited("UPDATE", {**in_review, "reviewer": 8}, {**in_review, "reviewer": 9}))
    assert reassigned == Fact("REASSIGNED", 9)
    assert flow.classify(audited("UPDATE", in_review, {**in_review, "notes": "edited"})) is None
    assert flow.classify(audited("DELETE", before={**individual, "state": "DRAFT"})) == Fact("DISCARDED")
    assert flow.classify(audited("DELETE", before={**individual, "state": "APPROVED"})) is None


def test_state_flow_end_path_depends_on_the_state_left_and_reopening_starts_over():
    flow = PLANNING_FOUNDATION
    carried = flow.classify(audited("UPDATE", {"state": "PREPARATION_DRAFT"}, {"state": "DIAGNOSIS_DRAFT"}))
    assert carried == Fact("DIAGNOSIS_DRAFT", attributes={"path": "reuse"})
    approved = flow.classify(audited("UPDATE", {"state": "PREPARATION_REVIEW"}, {"state": "DIAGNOSIS_DRAFT"}))
    assert approved == Fact("DIAGNOSIS_DRAFT")
    assert (
        flow.classify(audited("UPDATE", {"state": "DIAGNOSIS_DRAFT"}, {"state": "INVENTORY_REVIEW"})) is None
    )
    path = monitoring.replay(
        [
            SimpleNamespace(
                pk=1, code="START_PREPARATION_DRAFT", occurred_at=T0, responsible_id=None, corrects_id=None
            ),
            SimpleNamespace(
                pk=2,
                code="DIAGNOSIS_DRAFT",
                occurred_at=T0 + timedelta(hours=1),
                responsible_id=None,
                corrects_id=None,
                attributes={"path": "reuse"},
            ),
        ],
        flow.steps,
    )
    assert (path["state"], path["path"]) == ("COMPLETED", "reuse")
    decision = GOVERNANCE_DECISIONS
    reopened = decision.classify(audited("UPDATE", {"status": "IMPLEMENTED"}, {"status": "OPEN", "owner": 4}))
    assert reopened == Fact("REOPEN_OPEN", 4) and decision.steps["REOPEN_OPEN"].starts


def test_element_id_follows_the_diagram_builder():
    assert monitoring.element_id({"id": "a", "type": "userTask"}) == "Activity_a"
    assert monitoring.element_id({"id": "g", "type": "exclusiveGateway"}) == "Gateway_g"
    assert monitoring.element_id({"id": "p", "type": "parallelGateway"}) == "Gateway_p"
    assert monitoring.element_id({"id": "b", "type": "eventBasedGateway"}) == "Gateway_b"
    assert monitoring.element_id({"id": "s", "type": "startEvent"}) == "Event_s"
    assert (
        monitoring.element_id({"id": "t", "type": "userTask", "element_id": "Activity_custom"})
        == "Activity_custom"
    )


def test_execution_cycle_time_returns_none_when_timestamps_are_missing():
    from governance.execution_models import ExecutionCoverage, ExecutionState, ProcessExecution

    missing_start = ProcessExecution(
        state=ExecutionState.COMPLETED,
        coverage=ExecutionCoverage.FULL,
        started_at=None,
        ended_at=T0,
    )
    missing_end = ProcessExecution(
        state=ExecutionState.COMPLETED,
        coverage=ExecutionCoverage.FULL,
        started_at=T0,
        ended_at=None,
    )
    complete = ProcessExecution(
        state=ExecutionState.COMPLETED,
        coverage=ExecutionCoverage.FULL,
        started_at=T0,
        ended_at=T0 + timedelta(hours=3),
    )
    assert missing_start.cycle_time is None
    assert missing_end.cycle_time is None
    assert complete.cycle_time == timedelta(hours=3)
