"""Records frozen before compliance 0003 keep the Portuguese assessment codes and still read correctly."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from django.utils import timezone

from compliance.models import ControlAssessment
from governance.services import audit_presentation
from governance.services import process_execution as monitoring
from governance.services.instrumentations.base import Fact
from governance.services.instrumentations.comply import CONTROL_ASSESSMENT

T0 = timezone.make_aware(datetime(2026, 3, 2, 9))


def test_old_audit_snapshots_show_the_labels():
    state, result = (ControlAssessment._meta.get_field(name) for name in ("state", "result"))
    assert audit_presentation._field_display(state, "APROVADA") == "Approved"
    assert audit_presentation._field_display(result, "NAO_CONFORME") == "Not conforming"
    assert audit_presentation._field_display(state, "APPROVED") == "Approved"
    event = SimpleNamespace(
        action="UPDATE",
        object_type="compliance.controlassessment",
        before={"state": "SUBMETIDA"},
        after={"state": "DEVOLVIDA"},
        metadata={},
    )
    assert audit_presentation.event_action_label(event) == "Status: Submitted → Returned"


def test_old_audit_snapshots_classify_as_the_current_states():
    flow = CONTROL_ASSESSMENT
    created = SimpleNamespace(action="CREATE", before={}, after={"state": "RASCUNHO", "executor": 3})
    assert flow.classify(created) == Fact("START_DRAFT", 3)
    returned = SimpleNamespace(action="UPDATE", before={"state": "SUBMETIDA"}, after={"state": "DEVOLVIDA"})
    assert flow.classify(returned).code == "RETURNED"


def test_process_events_recorded_with_old_codes_replay():
    def event(pk, code, hours):
        at = T0 + timedelta(hours=hours)
        return SimpleNamespace(pk=pk, code=code, occurred_at=at, responsible_id=None, corrects_id=None)

    old = [event(1, "START_RASCUNHO", 0), event(2, "SUBMETIDA", 1), event(3, "DEVOLVIDA", 2)]
    new = [event(4, "SUBMITTED", 3), event(5, "APPROVED", 4)]
    result = monitoring.replay(old + new, CONTROL_ASSESSMENT.steps)
    assert (result["state"], result["outcome"], result["rework_count"]) == ("COMPLETED", "APPROVED", 1)
    assert [item["activity"] for item in result["occurrences"]] == ["prepare", "review", "prepare", "review"]
