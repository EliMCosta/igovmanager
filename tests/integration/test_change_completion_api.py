import pytest
from django.utils import timezone

from core.models import AuditEvent, Role
from governance.models import ChangeAssessment
from tests.support.access_tokens import mcp_key, tool_request
from tests.support.planning_helpers import plan_source_execution
from tests.support.releases import make_change
from tests.support.releases import release_actor as _fixture_actor
from tests.support.releases import release_reviewer as _fixture_reviewer
from tests.support.releases import release_setup as _fixture_setup
from work.reconciliation import reconcile_responsibilities

release_actor = _fixture_actor
release_reviewer = _fixture_reviewer
release_setup = _fixture_setup
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("channel", ["api", "mcp"])
@pytest.mark.parametrize("outcome", ["IMPLEMENTED", "FAILED"])
def test_change_completion_uses_domain_authority_and_audit(
    client, release_setup, unit, user_factory, channel, outcome
):
    s = release_setup
    change = make_change(s, unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(
        status="APPROVED", decision_at=timezone.now(), decision_by=s["reviewer"]
    )
    reconcile_responsibilities({s["actor"].pk})
    plan_source_execution(change)
    path = f"management/changes/{change.pk}/complete/"
    client.force_login(user_factory(role=Role.VIEWER, unit=unit))
    assert (
        client.post("/api/v1/" + path, {"outcome": "BOGUS"}, content_type="application/json").status_code
        == 403
    )
    assert client.post(
        "/api/v1/" + path, {"outcome": outcome, "reason": "No permission"}, content_type="application/json"
    ).status_code in {403, 404}
    client.force_login(s["actor"])
    assert (
        client.post(
            "/api/v1/management/changes/00000000-0000-0000-0000-000000000000/complete/",
            {"outcome": "BOGUS"},
            content_type="application/json",
        ).status_code
        == 404
    )
    invalid = client.post("/api/v1/" + path, {"outcome": "BOGUS"}, content_type="application/json")
    assert invalid.status_code == 400 and "outcome" in invalid.json()["error"]["detail"]
    data = {"outcome": outcome, "reason": "Execution result verified"}
    if channel == "api":
        client.force_login(s["actor"])
        response = client.post("/api/v1/" + path, data, content_type="application/json")
        assert response.status_code == 200, response.content
    else:
        _, raw = mcp_key(s["actor"], allow_write=True)
        assert tool_request(client, raw, "POST", path, data)[0] == 200
    change.refresh_from_db()
    assert change.status == outcome
    assert AuditEvent.objects.filter(
        object_id=str(change.pk), action=f"WORKFLOW_{outcome}", actor=s["actor"]
    ).exists()
