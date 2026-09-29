from datetime import datetime, timedelta
from types import SimpleNamespace

from django.utils import timezone

from governance import process_reference as reference
from governance.services import process_execution as monitoring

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
        nodes = {node["id"]: node for node in reference.get(key)["nodes"]}
        xml = reference.diagram(key)
        for step in instrumentation.steps.values():
            if step.to:
                assert step.to in nodes, (key, step.to)
                assert f'id="{monitoring.element_id(nodes[step.to])}"' in xml, (key, step.to)
