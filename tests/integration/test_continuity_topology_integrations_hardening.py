from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    Notification,
    Role,
    RoleAssignment,
)
from governance.forms import GLPIConnectionForm
from governance.models import (
    Application,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    ExerciseOutcome,
    NodeKind,
    ReferenceValueKind,
    RelationKind,
    Service,
    ServiceType,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.oversight import (
    approve_continuity_plan,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    require_exercise_lead,
    retire_continuity_plan,
    submit_continuity_plan,
)
from governance.services.topology import validate_edge
from integrations.glpi import GLPIError, LegacyGLPIClient, V11GLPIClient
from integrations.models import (
    GLPIConnection,
    GLPIVersion,
    GLPIWebhookSubscription,
    SyncDirection,
    WebhookEvent,
)
from integrations.operational_models import OperationalRecord, OperationalUpdate
from integrations.operations import send_governance_update
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import signature as release_signature
from integrations.security import sanitize_connection_error
from integrations.services import test_connection as check_glpi_connection
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution


def _make_custom_role(code: str, capability_codes: list[str]) -> AccessRole:
    role, _ = AccessRole.objects.get_or_create(code=code, defaults={"name": code})
    caps = list(Capability.objects.filter(code__in=capability_codes))
    assert len(caps) == len(set(capability_codes)), f"Missing capabilities: {capability_codes}"
    role.capabilities.set(caps)
    return role


def _make_plan(unit, owner, service=None, code="PC-HARD"):
    if service is None:
        service = Service.objects.create(
            name=f"Service {code}",
            service_type=ServiceType.TECHNICAL,
            description="Technical service",
            unit=unit,
            rto_hours=4,
            rpo_hours=2,
        )
    return ContinuityPlan.objects.create(
        code=code,
        title=f"Plan {code}",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Outage longer than 15 minutes.",
        recovery_procedure="Failover to standby site.",
        communication_plan="Notify unit leadership.",
        next_review=timezone.localdate() + timedelta(days=90),
    )


# ---------------------------------------------------------------------------
# Continuity Hardening Tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_continuity_detail_enforces_read_rbac_and_workflow_action_flags(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = _make_plan(unit, owner, code="PC-RBAC")

    # Stranger with no continuity capability gets explicit 403.
    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 403

    # Continuity reader from another unit gets 404 (no cross-unit IDOR).
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert client.get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 404

    # Custom updater without execute capability can still see can_submit=True and submit.
    updater_role = _make_custom_role(
        "CONT_UPDATER_ONLY",
        ["governance.continuity.read", "governance.continuity.update"],
    )
    updater = user_factory(role=None)
    RoleAssignment.objects.create(user=updater, role=updater_role, unit=unit)

    reviewer_only_role = _make_custom_role(
        "CONT_REVIEW_NO_APPROVE",
        ["governance.continuity.read", "governance.continuity.review"],
    )
    reviewer_only = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer_only, role=reviewer_only_role, unit=unit)

    client.force_login(updater)
    detail = client.get(reverse("management:continuity-detail", args=[plan.pk]))
    assert detail.status_code == 200
    assert detail.context["workflow"]["can_submit"] is True

    submitted = client.post(
        reverse("management:continuity-submit", args=[plan.pk]),
        {"reviewer": str(reviewer_only.pk)},
    )
    assert submitted.status_code == 302
    plan.refresh_from_db()
    assert plan.status == ContinuityPlanStatus.REVIEW

    # Reviewer without approve capability sees can_decide=True and can_approve=False.
    client.force_login(reviewer_only)
    review_detail = client.get(reverse("management:continuity-detail", args=[plan.pk]))
    assert review_detail.status_code == 200
    assert review_detail.context["workflow"]["can_decide"] is True
    assert review_detail.context["workflow"]["can_approve"] is False
    assert reverse("management:continuity-approve", args=[plan.pk]) not in review_detail.content.decode()


@pytest.mark.django_db
def test_continuity_plan_rejects_inactive_owner_and_unit_drift_with_exercises(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    inactive_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    inactive_user.is_active = False
    inactive_user.save(update_fields=["is_active"])

    service = Service.objects.create(
        name="Primary service", service_type=ServiceType.TECHNICAL, description="d", unit=unit
    )
    other_service = Service.objects.create(
        name="Other unit service", service_type=ServiceType.TECHNICAL, description="d", unit=other_unit
    )

    # Inactive owner rejected on create.
    bad_plan = ContinuityPlan(
        code="PC-INACT",
        title="Inactive owner plan",
        service=service,
        unit=unit,
        owner=inactive_user,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Outage",
        recovery_procedure="Recover",
        communication_plan="Notify",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    with pytest.raises(ValidationError) as exc:
        bad_plan.full_clean()
    assert "owner" in exc.value.message_dict

    # Plan with exercises cannot drift to another unit even by a globally scoped manager.
    plan = _make_plan(unit, owner, service=service, code="PC-DRIFT")
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate() + timedelta(days=5),
        led_by=owner,
    )

    client.force_login(owner)
    resp = client.patch(
        f"/api/v1/management/continuity/{plan.pk}/",
        {"unit": str(other_unit.pk), "service": str(other_service.pk)},
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert "unit" in resp.json()["error"]["detail"]
    plan.refresh_from_db()
    assert plan.unit_id == unit.pk


@pytest.mark.django_db
def test_continuity_plan_api_derives_unit_and_blocks_non_editable_state(
    client, unit, user_factory, monkeypatch
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="API parity service", service_type=ServiceType.TECHNICAL, description="d", unit=unit
    )
    client.force_login(owner)
    # Create without unit: derived from target service (parity with ContinuityPlanForm).
    created = client.post(
        "/api/v1/management/continuity/",
        {
            "code": "PC-DERIVED",
            "title": "Derived unit plan",
            "service": str(service.pk),
            "owner": owner.pk,
            "strategy": str(reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE").pk),
            "activation_criteria": "Outage",
            "recovery_procedure": "Restore",
            "communication_plan": "Notify",
            "next_review": (timezone.localdate() + timedelta(days=60)).isoformat(),
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    plan = ContinuityPlan.objects.get(pk=created.json()["id"])
    assert plan.unit_id == unit.pk

    # Submitted plan cannot be edited via API.
    submit_continuity_plan(plan, owner, reviewer)
    blocked = client.patch(
        f"/api/v1/management/continuity/{plan.pk}/",
        {"title": "Mutated during review"},
        content_type="application/json",
    )
    assert blocked.status_code == 403
    plan.refresh_from_db()
    assert plan.title == "Derived unit plan"

    # Web continuity_edit rejects a concurrent transition to REVIEW detected under select_for_update.
    plan_for_web = _make_plan(unit, owner, service=service, code="PC-WEBLOCK")
    edit_url = reverse("management:continuity-edit", args=[plan_for_web.pk])
    form = client.get(edit_url).context["form"]
    data = {name: value for name, value in form.initial.items() if value is not None and name in form.fields}
    data |= {
        "title": "Concurrent web edit",
        "owner": owner.pk,
        "service": service.pk,
        "strategy": plan_for_web.strategy_id,
    }
    from django.contrib.messages import get_messages

    from governance.management_views import continuity as continuity_views

    original_lock_graph = continuity_views.lock_graph

    def race_submit():
        original_lock_graph()
        ContinuityPlan.objects.filter(pk=plan_for_web.pk).update(status=ContinuityPlanStatus.REVIEW)

    monkeypatch.setattr(continuity_views, "lock_graph", race_submit)
    web_blocked = client.post(edit_url, data)
    assert web_blocked.status_code == 302, (
        web_blocked.context["form"].errors
        if web_blocked.context and "form" in web_blocked.context
        else web_blocked.content[:500]
    )
    assert any("not available for change" in str(m) for m in get_messages(web_blocked.wsgi_request))
    plan_for_web.refresh_from_db()
    assert plan_for_web.title == "Plan PC-WEBLOCK"


@pytest.mark.django_db
def test_continuity_exercise_hardening_inactive_lead_validation_and_retirement_cleanup(
    client, unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    inactive_lead = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    inactive_lead.is_active = False
    inactive_lead.save(update_fields=["is_active"])

    plan = _make_plan(unit, owner, code="PC-EX-HARD")
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)

    # Deactivated lead rejected by helper and API.
    with pytest.raises(ValidationError) as exc:
        require_exercise_lead(plan, inactive_lead)
    assert "led_by" in exc.value.message_dict

    client.force_login(owner)
    bad_lead = client.post(
        "/api/v1/management/continuity/exercises/",
        {
            "plan": str(plan.pk),
            "exercise_type": str(reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL").pk),
            "scheduled_for": timezone.localdate().isoformat(),
            "led_by": inactive_lead.pk,
        },
        content_type="application/json",
    )
    assert bad_lead.status_code == 400
    assert "led_by" in bad_lead.json()["error"]["detail"]

    # Valid API create records PLAN_EXERCISE transition (parity with web view).
    created = client.post(
        "/api/v1/management/continuity/exercises/",
        {
            "plan": str(plan.pk),
            "exercise_type": str(reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL").pk),
            "scheduled_for": timezone.localdate().isoformat(),
            "led_by": owner.pk,
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    exercise = ContinuityExercise.objects.get(pk=created.json()["id"])
    assert AuditEvent.objects.filter(
        object_type="governance.continuityexercise",
        object_id=str(exercise.pk),
        action="WORKFLOW_PLAN_EXERCISE",
    ).exists()

    # Planned exercise cannot hold execution dates or achieved RTO/RPO.
    exercise.achieved_rto_hours = Decimal("1.00")
    with pytest.raises(ValidationError) as exc:
        exercise.full_clean()
    assert "outcome" in exc.value.message_dict
    exercise.refresh_from_db()

    # Negative RTO rejected at serializer level on API complete.
    bad_complete = client.post(
        f"/api/v1/management/continuity/exercises/{exercise.pk}/complete/",
        {
            "outcome": ExerciseOutcome.SUCCESS,
            "occurred_on": timezone.localdate().isoformat(),
            "achieved_rto_hours": "-2.00",
        },
        content_type="application/json",
    )
    assert bad_complete.status_code == 400
    assert "achieved_rto_hours" in bad_complete.json()["error"]["detail"]

    # Non-exercisable plan blocks GET on completion form.
    ContinuityPlan.objects.filter(pk=plan.pk).update(status=ContinuityPlanStatus.REVIEW)
    assert (
        client.get(reverse("management:continuity-exercise-complete", args=[exercise.pk])).status_code == 403
    )
    ContinuityPlan.objects.filter(pk=plan.pk).update(status=ContinuityPlanStatus.APPROVED)

    # Partial result opens action notification; retiring the plan settles it.
    plan_execution(continuity=plan)
    complete_continuity_exercise(
        exercise,
        owner,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=timezone.localdate(),
        achieved_rto_hours=Decimal("6.00"),
        findings="Missed RTO.",
    )
    notice = Notification.objects.get(recipient=owner, dedup_key__startswith="continuity-review-required:")
    assert notice.read_at is None
    retire_continuity_plan(plan, owner, reason="Superseded by new architecture.")
    notice.refresh_from_db()
    assert notice.read_at is not None

    # Stale/non-existent exercise raises clean ValidationError instead of DoesNotExist.
    ghost = ContinuityExercise(plan=plan)
    with pytest.raises(ValidationError):
        cancel_continuity_exercise(ghost, owner, reason="Gone")


# ---------------------------------------------------------------------------
# Topology & Impact Hardening Tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_topology_node_blocks_whitespace_external_id_and_incompatible_kind_change(client, unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    whitespace_node = TopologyNode(
        kind=NodeKind.CI,
        label="Blank external",
        unit=unit,
        external_source="   ",
        external_id="   ",
    )
    with pytest.raises(ValidationError):
        whitespace_node.full_clean()

    app = Application.objects.create(name="Portal app", description="App", unit=unit)
    ext_ci = TopologyNode.objects.create(
        kind=NodeKind.CI,
        label="External hypervisor",
        unit=unit,
        external_source="cmdb",
        external_id="hv-1",
    )
    TopologyEdge.objects.create(
        source=app.topology_node,
        target=ext_ci,
        relation=RelationKind.HOSTED_ON,
    )

    client.force_login(architect)
    # Changing ext_ci from CI to CONTRACT would invalidate Application --HOSTED_ON--> ext_ci.
    resp = client.patch(
        f"/api/v1/management/topology/inventory/{ext_ci.pk}/",
        {"kind": NodeKind.CONTRACT},
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert "kind" in resp.json()["error"]["detail"]
    ext_ci.refresh_from_db()
    assert ext_ci.kind == NodeKind.CI

    # Unknown relation string raises ValidationError (not KeyError).
    with pytest.raises(ValidationError):
        validate_edge(TopologyEdge(source=app.topology_node, target=ext_ci, relation="UNKNOWN"))


@pytest.mark.django_db
def test_topology_node_scope_blocks_canonical_ci_and_hides_button_for_readonly(client, unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    ci = ConfigurationItem.objects.create(name="Canonical DB", description="DB", unit=unit)
    # Simulate an external_source annotation on a canonical node: it must stay canonical and non-rescopable.
    TopologyNode.objects.filter(pk=ci.topology_node.pk).update(external_source="cmdb", external_id="db-1")
    ext_ci = TopologyNode.objects.create(
        kind=NodeKind.CI, label="External switch", unit=unit, external_source="cmdb", external_id="sw-2"
    )

    client.force_login(architect)
    assert (
        client.get(reverse("management:topology-node-scope", args=[ci.topology_node.pk])).status_code == 404
    )
    page = client.get(reverse("management:topology"), {"root": str(ci.topology_node.pk)})
    assert page.status_code == 200
    assert page.context["can_scope_node"] is False

    # Read-only user sees can_scope_node=False even on a true external CI.
    client.force_login(viewer)
    viewer_page = client.get(reverse("management:topology"), {"root": str(ext_ci.pk)})
    assert viewer_page.status_code == 200
    assert viewer_page.context["can_scope_node"] is False


@pytest.mark.django_db
def test_topology_matrix_export_api_supports_drf_auth_and_enforces_export_capability(unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    read_only_role = _make_custom_role("TOPO_READ_NO_EXPORT", ["portfolio.topology.read"])
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=read_only_role, unit=unit)

    business = Service.objects.create(
        name="Public portal", service_type=ServiceType.BUSINESS, description="d", unit=unit
    )
    ci = ConfigurationItem.objects.create(name="Core DB", description="d", unit=unit)
    TopologyEdge.objects.create(
        source=business.topology_node, target=ci.topology_node, relation=RelationKind.DEPENDS_ON
    )

    api = APIClient()
    # DRF force_authenticate (no Django session cookie): must return 200 CSV, never 302 login redirect.
    api.force_authenticate(user=architect)
    exported = api.get("/api/v1/management/topology/matrix/export.csv/")
    assert exported.status_code == 200
    body = b"".join(exported.streaming_content).decode("utf-8")
    assert "Public portal" in body and "Core DB" in body

    # Reader without export capability gets 403 JSON, not 302.
    api.force_authenticate(user=reader)
    denied = api.get("/api/v1/management/topology/matrix/export.csv/")
    assert denied.status_code == 403


@pytest.mark.django_db
def test_topology_edge_api_delete_audits_and_web_delete_handles_validation_error(
    client, unit, user_factory, monkeypatch
):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    svc = Service.objects.create(
        name="App svc", service_type=ServiceType.TECHNICAL, description="d", unit=unit
    )
    ci = ConfigurationItem.objects.create(name="App host", description="d", unit=unit)
    edge = TopologyEdge.objects.create(
        source=svc.topology_node, target=ci.topology_node, relation=RelationKind.DEPENDS_ON
    )

    client.force_login(architect)

    # Simulate protect_catalog_edges raising ValidationError during web delete: must not 500.
    def reject_delete(*args, **kwargs):
        raise ValidationError("Change dependencies in a new version of the item.")

    monkeypatch.setattr("governance.models.TopologyEdge.delete", reject_delete)
    resp = client.post(
        reverse("management:edge-delete", args=[edge.pk]),
        {"reason": "Cleanup"},
    )
    assert resp.status_code == 200
    assert TopologyEdge.objects.filter(pk=edge.pk).exists()
    monkeypatch.undo()

    # API DELETE removes edge, shrinks closure, and appends TOPOLOGY_EDGE_REMOVED audit event.
    deleted = client.delete(f"/api/v1/management/topology/relationships/{edge.pk}/")
    assert deleted.status_code == 204
    assert not TopologyEdge.objects.filter(pk=edge.pk).exists()
    assert not TopologyReachability.objects.filter(
        ancestor=svc.topology_node, descendant=ci.topology_node
    ).exists()
    assert AuditEvent.objects.filter(
        action="TOPOLOGY_EDGE_REMOVED",
        object_type="governance.topologyedge",
        object_id=str(edge.pk),
        source="API",
    ).exists()


# ---------------------------------------------------------------------------
# Integrations Layer Hardening Tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_glpi_webhook_rejects_oversized_payload_with_413_and_logs_security_event(client, settings, caplog):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    conn = GLPIConnection.objects.create(
        name="GLPI Oversize",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V11,
        app_token="app-tok-1234",
        user_token="usr-tok-1234",
        client_id="cid",
        client_secret="csec-1234",
        oauth_username="user",
        oauth_password="opwd-1234",
    )
    sub = GLPIWebhookSubscription.objects.create(connection=conn, item_type="Computer")
    oversized = b'{"itemtype":"Computer","id":1,"pad":"' + (b"x" * (1024 * 1024 + 100)) + b'"}'
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(sub.secret.encode(), oversized + ts.encode(), hashlib.sha256).hexdigest()

    with caplog.at_level("WARNING", logger="govtic.security"):
        resp = client.post(
            reverse("integrations:glpi-subscription-webhook", args=[conn.pk, sub.pk]),
            data=oversized,
            content_type="application/json",
            HTTP_X_GLPI_TIMESTAMP=ts,
            HTTP_X_GLPI_SIGNATURE=sig,
        )
    assert resp.status_code == 413
    assert not WebhookEvent.objects.filter(connection=conn).exists()
    assert any(
        getattr(rec, "security_event", None) == "WEBHOOK_REJECTED"
        and getattr(rec, "reason", None) == "payload_too_large"
        for rec in caplog.records
    )


@pytest.mark.django_db
def test_glpi_error_sanitization_and_inactive_owner_blocked_in_operations(
    unit, user_factory, settings, monkeypatch
):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    conn = GLPIConnection.objects.create(
        name="GLPI Secret Scrub",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V11,
        direction=SyncDirection.BIDIRECTIONAL,
        operational_unit=unit,
        operational_owner=owner,
        app_token="super-app-token-999",
        user_token="super-user-token-888",
        client_id="cid",
        client_secret="super-client-secret-777",
        oauth_username="svc",
        oauth_password="super-oauth-pass-666",
        webhook_secret="super-webhook-secret-555",
    )

    scrubbed = sanitize_connection_error(
        conn,
        "Auth failed with super-app-token-999 and super-oauth-pass-666 and super-webhook-secret-555",
    )
    assert "super-app-token-999" not in scrubbed
    assert "super-oauth-pass-666" not in scrubbed
    assert "super-webhook-secret-555" not in scrubbed
    assert "[REDACTED]" in scrubbed

    class LeakingClient:
        def test_connection(self):
            raise RuntimeError("Upstream failed with super-client-secret-777")

        def close(self):
            pass

    monkeypatch.setattr("integrations.services.client_for", lambda c: LeakingClient())
    with pytest.raises(ValidationError):
        check_glpi_connection(conn, actor=owner)
    conn.refresh_from_db()
    assert "super-client-secret-777" not in conn.last_error
    assert "[REDACTED]" in conn.last_error

    # Deactivated owner cannot drive outbound operational writebacks.
    record = OperationalRecord.objects.create(
        connection=conn,
        external_type="Ticket",
        external_id="42",
        kind="INCIDENT",
        status="1",
        title="Outage",
        unit=unit,
        owner=owner,
        observation_digest="a" * 64,
    )
    update = OperationalUpdate.objects.create(
        title="Change status",
        unit=unit,
        owner=owner,
        record=record,
        event_key="k" * 64,
        content="Update text",
    )
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    with pytest.raises(GLPIError, match="disabled or its owner no longer has permission"):
        send_governance_update(update.pk)

    # Already-SENT update is not overwritten if a late error happens.
    OperationalUpdate.objects.filter(pk=update.pk).update(state="SENT", error="", remote_id="99")
    assert send_governance_update(update.pk) == {"state": "SENT"}
    update.refresh_from_db()
    assert update.error == ""


def test_glpi_clients_reject_invalid_json_and_malformed_tokens(monkeypatch):
    conn10 = GLPIConnection(
        name="v10",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="usr",
    )
    client10 = LegacyGLPIClient(conn10)

    # Empty session token rejected.
    monkeypatch.setattr(
        "integrations.glpi._bounded_request",
        lambda *a, **kw: httpx.Response(200, json={"session_token": "   "}),
    )
    with pytest.raises(GLPIError, match="valid session token"):
        client10._session_token()

    # Non-JSON 200 HTML response raises GLPIError (not JSONDecodeError).
    client10._token = "valid-tok"
    monkeypatch.setattr(
        "integrations.glpi._bounded_request",
        lambda *a, **kw: httpx.Response(200, content=b"<html>PHP Fatal Error</html>"),
    )
    with pytest.raises(GLPIError, match="invalid JSON"):
        client10.request("GET", "Computer")

    conn11 = GLPIConnection(
        name="v11",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V11,
        client_id="cid",
        client_secret="sec",
        oauth_username="u",
        oauth_password="p",
        app_token="app",
        user_token="usr",
    )
    client11 = V11GLPIClient(conn11)

    # Empty access token or negative expires_in rejected.
    monkeypatch.setattr(
        "integrations.glpi._bounded_request",
        lambda *a, **kw: httpx.Response(200, json={"access_token": "", "expires_in": 3600}),
    )
    with pytest.raises(GLPIError, match="valid OAuth2 token"):
        client11._access_token()

    # Huge expires_in clamped safely without OverflowError.
    monkeypatch.setattr(
        "integrations.glpi._bounded_request",
        lambda *a, **kw: httpx.Response(200, json={"access_token": "tok-11", "expires_in": 10**18}),
    )
    assert client11._access_token() == "tok-11"
    assert conn11.token_expires_at is not None

    # Non-JSON 200 HTML response on V11 raises GLPIError.
    monkeypatch.setattr(
        "integrations.glpi._bounded_request",
        lambda *a, **kw: httpx.Response(200, content=b"<html>Maintenance</html>"),
    )
    with pytest.raises(GLPIError, match="invalid JSON"):
        client11.request("GET", "Assets/Computer")


@pytest.mark.django_db
def test_glpi_webhook_subscription_api_audits_and_form_base_url_parity(client, user_factory, settings):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    admin_user = user_factory(role=Role.ADMIN)
    conn = GLPIConnection.objects.create(
        name="GLPI API Audit",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app-123456",
        user_token="usr-123456",
    )

    # Form trailing-slash parity: adding "/" does not falsely trigger secret retype.
    form = GLPIConnectionForm(
        data={
            "name": conn.name,
            "base_url": "https://glpi.example.gov.br/",
            "supplier_tax_country": "BR",
            "version": GLPIVersion.V10,
            "api_version": "v2.3",
            "direction": SyncDirection.READ_ONLY,
            "enabled": True,
            "sync_interval_minutes": 15,
        },
        instance=conn,
    )
    assert form.is_valid(), form.errors

    client.force_login(admin_user)
    created = client.post(
        "/api/v1/settings/integrations/webhook-subscriptions/",
        {"connection": str(conn.pk), "item_type": "Computer", "enabled": True},
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    assert created["Cache-Control"] == "private, no-store"
    sub_id = created.json()["id"]
    first_secret = created.json()["secret"]
    assert AuditEvent.objects.filter(
        action="GLPI_WEBHOOK_SUBSCRIPTION_CREATED", object_id=sub_id, source="API"
    ).exists()

    # Duplicate subscription returns clean 400.
    dup = client.post(
        "/api/v1/settings/integrations/webhook-subscriptions/",
        {"connection": str(conn.pk), "item_type": "Computer", "enabled": True},
        content_type="application/json",
    )
    assert dup.status_code == 400

    # Rotate secret sets Cache-Control and appends audit event.
    rotated = client.post(f"/api/v1/settings/integrations/webhook-subscriptions/{sub_id}/rotate/")
    assert rotated.status_code == 200
    assert rotated["Cache-Control"] == "private, no-store"
    assert rotated.json()["secret"] != first_secret
    assert AuditEvent.objects.filter(
        action="GLPI_WEBHOOK_SECRET_ROTATED", object_id=sub_id, source="API"
    ).exists()


@pytest.mark.django_db
def test_release_callback_logs_expired_timestamp_security_event(client, unit, user_factory, settings, caplog):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://deploy.example.gov.br"}
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = ReleaseExecutor.objects.create(
        name="Automated executor",
        unit=unit,
        manual=False,
        endpoint="https://deploy.example.gov.br/hooks",
        secret="s" * 40,
    )
    from governance.release_models import DeploymentTarget, Release, ReleaseStage

    target = DeploymentTarget.objects.create(unit=unit, environment="PRODUCTION", audience="General")
    release = Release.objects.create(
        code="REL-CB-1",
        title="Rel",
        unit=unit,
        owner=actor,
        justification="Security update",
        acceptance_criteria="Smoke test passes",
        communication="Notify stakeholders",
        deployment_plan="Deploy package",
        rollback_plan="Restore snapshot",
    )
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Production",
        target=target,
        executor=executor,
        planned_start=now,
        planned_end=now + timedelta(hours=1),
    )
    execution = ReleaseExecution.objects.create(
        stage=stage, executor=executor, action="DEPLOY", state="RUNNING", requested_by=actor
    )
    body = json.dumps({"schema_version": 1, "operation_id": str(execution.pk)}).encode()
    expired_ts = str(int(time.time()) - 600)
    sig = release_signature(executor.secret, body, expired_ts)
    with caplog.at_level("WARNING", logger="govtic.security"):
        resp = client.post(
            reverse("release-callback", args=[execution.pk]),
            data=body,
            content_type="application/json",
            HTTP_X_GOVTIC_TIMESTAMP=expired_ts,
            HTTP_X_GOVTIC_SIGNATURE=sig,
        )
    assert resp.status_code == 401
    assert any(
        getattr(rec, "security_event", None) == "RELEASE_SIGNATURE_REJECTED"
        and getattr(rec, "reason", None) == "invalid_signature_or_timestamp"
        for rec in caplog.records
    )


@pytest.mark.django_db
def test_glpi_connection_updates_lock_audit_trail_before_connection_row(
    client, user_factory, settings, monkeypatch
):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    admin_user = user_factory(role=Role.ADMIN)
    conn = GLPIConnection.objects.create(
        name="GLPI Lock Order",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app-123456",
        user_token="usr-123456",
    )
    events: list[str] = []
    orig_lock_trail = AuditEvent.lock_trail
    orig_sfu = GLPIConnection.objects.__class__.select_for_update

    def track_lock_trail(cls=AuditEvent):
        events.append("lock_trail")
        return orig_lock_trail()

    def track_sfu(self, *args, **kwargs):
        if self.model is GLPIConnection:
            events.append("connection_sfu")
        return orig_sfu(self, *args, **kwargs)

    monkeypatch.setattr(AuditEvent, "lock_trail", classmethod(track_lock_trail))
    monkeypatch.setattr(GLPIConnection.objects.__class__, "select_for_update", track_sfu)

    client.force_login(admin_user)
    api_resp = client.patch(
        f"/api/v1/settings/integrations/glpi/{conn.pk}/",
        {"sync_interval_minutes": 20},
        content_type="application/json",
    )
    assert api_resp.status_code == 200, api_resp.content
    assert events.index("lock_trail") < events.index("connection_sfu")

    events.clear()
    web_resp = client.post(
        reverse("management:integration-edit", args=[conn.pk]),
        {
            "name": conn.name,
            "base_url": conn.base_url,
            "supplier_tax_country": "BR",
            "version": GLPIVersion.V10,
            "api_version": "v2.3",
            "direction": SyncDirection.READ_ONLY,
            "enabled": True,
            "sync_interval_minutes": 25,
        },
    )
    assert web_resp.status_code == 302
    assert events.index("lock_trail") < events.index("connection_sfu")
