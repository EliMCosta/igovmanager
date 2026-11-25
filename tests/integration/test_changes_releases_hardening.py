"""Regression tests for Changes and Releases backend hardening."""

from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from governance.models import (
    Application,
    ChangeAssessment,
    ChangeStatus,
    Contract,
    GovernanceRisk,
    ReferenceValueKind,
    Supplier,
)
from governance.release_models import DeploymentState, ReleaseStage
from governance.service_management_models import ChangePolicy
from governance.services.oversight import assess_change, close_change, decide_change
from governance.services.release_activation import finish_activation, start_activation
from governance.services.releases import accept_stage, approve_release, schedule_releases, start_execution
from governance.services.service_management import authorize_standard, revoke_policy
from integrations.models import GLPIConnection
from integrations.operations import import_record, refer_to_change
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import _validate_queued_execution
from tests.support.client import refused_post
from tests.support.governance_oversight import join_change_board, reference
from tests.support.planning_helpers import plan_source_execution
from tests.support.releases import (
    callback as release_callback_helper,
)
from tests.support.releases import (
    dispatch as release_dispatch_helper,
)
from tests.support.releases import (
    make_change,
    make_policy,
)
from tests.support.releases import (
    release_actor as _fixture_actor,
)
from tests.support.releases import (
    release_reviewer as _fixture_reviewer,
)
from tests.support.releases import (
    release_setup as _fixture_setup,
)
from work.reconciliation import reconcile_responsibilities

release_actor = _fixture_actor
release_reviewer = _fixture_reviewer
release_setup = _fixture_setup

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _role_with(code: str, capabilities: list[str]) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.add(*Capability.objects.filter(code__in=capabilities))
    return role


def _make_draft_change(unit, owner, *, requester=None, **extra):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        title=extra.pop("title", "Hardening change"),
        description=extra.pop("description", "Hardening description"),
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, extra.get("operational_class", "NORMAL")),
        owner=owner,
        requester=requester or owner,
        planned_start=extra.pop("planned_start", start),
        planned_end=extra.pop("planned_end", start + timedelta(hours=2)),
        likelihood=extra.pop("likelihood", 2),
        **extra,
    )
    app = Application.objects.create(name=f"App {uuid4().hex[:6]}", description="App", unit=unit)
    change.target_nodes.add(app.topology_node)
    return change


# ---------------------------------------------------------------------------
# Changes hardening tests
# ---------------------------------------------------------------------------


def test_change_api_reassign_uses_changes_review_reassign_capability(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    board = join_change_board(unit, reviewer_a)
    board.members.add(reviewer_b)
    change = assess_change(_make_draft_change(unit, owner), owner, reviewer_a)

    review_reassign_role = _role_with(
        "CHG_REV_REASSIGN",
        ["governance.changes.read", "governance.changes.reassign"],
    )
    review_reassigner = user_factory(role=None)
    RoleAssignment.objects.create(user=review_reassigner, role=review_reassign_role, unit=unit)

    manage_only_role = _role_with(
        "CHG_MGT_REASSIGN",
        ["governance.changes.read", CapabilityCode.CHANGES_MANAGE],
    )
    manage_reassigner = user_factory(role=None)
    RoleAssignment.objects.create(user=manage_reassigner, role=manage_only_role, unit=unit)

    url = f"/api/v1/management/changes/{change.pk}/reassign/"
    # Legacy CHANGES_MANAGE alone must be denied with 403 (not bypassed to 400).
    client.force_login(manage_reassigner)
    assert client.post(url, {"reviewer": reviewer_b.pk, "reason": "Wrong capability"}).status_code == 403

    client.force_login(review_reassigner)
    response = client.post(
        url,
        {"reviewer": reviewer_b.pk, "reason": "Reviewer unavailable"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    change.refresh_from_db()
    assert change.decision_reviewer_id == reviewer_b.pk


def test_change_api_cancel_allows_own_draft_withdrawal_with_update_and_blocks_others(
    client, unit, user_factory
):
    update_role = _role_with("CHG_UPD_ONLY", ["governance.changes.read", "governance.changes.update"])
    owner = user_factory(role=None)
    other_updater = user_factory(role=None)
    RoleAssignment.objects.create(user=owner, role=update_role, unit=unit)
    RoleAssignment.objects.create(user=other_updater, role=update_role, unit=unit)

    draft = _make_draft_change(unit, owner, requester=owner)
    url = f"/api/v1/management/changes/{draft.pk}/cancel/"

    # Another update-only user cannot cancel someone else's draft.
    client.force_login(other_updater)
    assert client.post(url, {"reason": "Not mine"}, content_type="application/json").status_code == 403

    # The owner/requester can withdraw their own draft with update permission (UI/API parity).
    client.force_login(owner)
    ok = client.post(url, {"reason": "Withdrawing own draft"}, content_type="application/json")
    assert ok.status_code == 200, ok.content
    draft.refresh_from_db()
    assert draft.status == ChangeStatus.CANCELLED

    # Even the owner with update-only permission cannot cancel an APPROVED change.
    approved = _make_draft_change(unit, owner, requester=owner)
    ChangeAssessment.objects.filter(pk=approved.pk).update(status=ChangeStatus.APPROVED)
    assert (
        client.post(
            f"/api/v1/management/changes/{approved.pk}/cancel/",
            {"reason": "Too late"},
            content_type="application/json",
        ).status_code
        == 403
    )


def test_change_detail_hides_submit_for_update_only_user(client, unit, user_factory):
    update_role = _role_with("CHG_UPD_VIEW", ["governance.changes.read", "governance.changes.update"])
    exec_role = _role_with(
        "CHG_EXEC_VIEW",
        ["governance.changes.read", "governance.changes.update", "governance.changes.execute"],
    )
    updater = user_factory(role=None)
    executor = user_factory(role=None)
    RoleAssignment.objects.create(user=updater, role=update_role, unit=unit)
    RoleAssignment.objects.create(user=executor, role=exec_role, unit=unit)
    change = _make_draft_change(unit, updater)

    client.force_login(updater)
    resp_upd = client.get(reverse("management:change-detail", args=[change.pk]))
    assert resp_upd.status_code == 200
    assert resp_upd.context["workflow"]["can_edit"] is True
    assert resp_upd.context["workflow"]["can_submit"] is False

    client.force_login(executor)
    resp_exec = client.get(reverse("management:change-detail", args=[change.pk]))
    assert resp_exec.status_code == 200
    assert resp_exec.context["workflow"]["can_submit"] is True


def test_change_decide_rejects_malformed_meeting_date_and_unsafe_minutes_url(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    join_change_board(unit, decider)
    change = assess_change(_make_draft_change(unit, owner), owner, decider)
    client.force_login(decider)

    # API: malformed date must return 400 (not silently fall back to today).
    bad_api = client.post(
        f"/api/v1/management/changes/{change.pk}/approve/",
        {"notes": "Approved", "meeting_date": "not-a-date"},
        content_type="application/json",
    )
    assert bad_api.status_code == 400
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED

    # API: non-http(s) URL scheme must be rejected.
    bad_scheme = client.post(
        f"/api/v1/management/changes/{change.pk}/approve/",
        {"notes": "Approved", "minutes_url": "ftp://minutes.example/file"},
        content_type="application/json",
    )
    assert bad_scheme.status_code == 400
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED

    # UI: malformed date must be rejected and keep change in ASSESSED.
    ui_resp = client.post(
        reverse("management:change-decide", args=[change.pk, "approve"]),
        {"notes": "Approved", "meeting_date": "2026/01/05"},
    )
    assert ui_resp.status_code == 302
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED


def test_change_serializer_treats_implementation_notes_as_read_only(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    app = Application.objects.create(name="API Target", description="App", unit=unit)
    start = timezone.now() + timedelta(days=1)
    client.force_login(owner)

    created = client.post(
        "/api/v1/management/changes/",
        {
            "title": "API Change",
            "description": "Desc",
            "unit": str(unit.pk),
            "owner": owner.pk,
            "requester": owner.pk,
            "change_type": str(reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL").pk),
            "planned_start": start.isoformat(),
            "planned_end": (start + timedelta(hours=1)).isoformat(),
            "likelihood": 2,
            "target_nodes": [str(app.topology_node.pk)],
            "implementation_notes": "Forged closure note",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    change = ChangeAssessment.objects.get(pk=created.json()["id"])
    assert change.implementation_notes == ""

    patched = client.patch(
        f"/api/v1/management/changes/{change.pk}/",
        {"implementation_notes": "Still forged"},
        content_type="application/json",
    )
    assert patched.status_code == 200
    change.refresh_from_db()
    assert change.implementation_notes == ""


def test_change_blocks_unit_drift_when_linked_to_stage_or_operational_record(
    client, release_setup, unit, other_unit
):
    s = release_setup
    RoleAssignment.objects.create(
        user=s["actor"], role=s["actor"].role_assignments.first().role, unit=other_unit
    )
    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].save()

    change.unit = other_unit
    with pytest.raises(ValidationError) as exc:
        change.clean()
    assert "unit" in exc.value.message_dict

    # OperationalRecord link also blocks unit drift.
    change2 = make_change(s, unit)
    conn = GLPIConnection.objects.create(
        name="Ops",
        direction="BIDIRECTIONAL",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(conn, "Problem", {"id": 99, "name": "Incident root cause", "status": 2})
    refer_to_change(actor=s["actor"], record=record, change=change2)
    change2.unit = other_unit
    with pytest.raises(ValidationError) as exc2:
        change2.clean()
    assert "unit" in exc2.value.message_dict

    # Creating from ?stage= locks unit in form.
    client.force_login(s["actor"])
    s["stage"].change = None
    s["stage"].save()
    form_resp = client.get(reverse("management:change-create") + f"?stage={s['stage'].pk}")
    assert form_resp.status_code == 200
    assert form_resp.context["form"].fields["unit"].disabled is True


def test_change_m2m_signal_blocks_reverse_target_mutation_and_stale_instance_status(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    join_change_board(unit, decider)
    change = _make_draft_change(unit, owner)
    stale_ref = ChangeAssessment.objects.get(pk=change.pk)
    node = change.target_nodes.get()
    extra_app = Application.objects.create(name="Extra", description="Extra", unit=unit)

    assess_change(change, owner, decider)
    assert stale_ref.status == ChangeStatus.DRAFT  # stale in-memory state

    # Stale instance cannot mutate target_nodes once DB status moved to ASSESSED.
    with transaction.atomic(), pytest.raises(ValidationError):
        stale_ref.target_nodes.add(extra_app.topology_node)

    # Reverse relation mutation from TopologyNode is also blocked.
    with transaction.atomic(), pytest.raises(ValidationError):
        node.change_assessments.remove(change)


def test_change_close_implemented_blocked_when_authorization_stale_or_policy_revoked(release_setup, unit):
    s = release_setup
    policy = make_policy(s, unit, mode="AUTOMATIC")
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="Passed",
    )
    change = authorize_standard(actor=s["actor"], change=change)
    reconcile_responsibilities({s["actor"].pk})
    plan_source_execution(change)

    revoke_policy(actor=s["reviewer"], record=policy, notes="Security advisory")
    with pytest.raises(ValidationError):
        close_change(change, s["actor"], outcome=ChangeStatus.IMPLEMENTED, notes="Attempted anyway")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED


def test_change_cancel_and_replan_blocked_while_release_execution_active(release_setup, unit):
    s = release_setup
    plan_source_execution(s["release"])
    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].planned_start, s["stage"].planned_end = change.planned_start, change.planned_end
    s["stage"].save()
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Approved")
    reconcile_responsibilities({s["actor"].pk})
    plan_source_execution(change)
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])

    for outcome in (ChangeStatus.CANCELLED, ChangeStatus.RETURNED):
        with pytest.raises(ValidationError, match="pending executions"):
            close_change(change, s["actor"], outcome=outcome, notes="Interrupting active deploy")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED


def test_change_policy_scoped_on_api_create_and_preserved_when_unreadable(
    client, release_setup, unit, other_unit, user_factory
):
    s = release_setup
    other_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    other_app = Application.objects.create(name="Other Unit App", description="App", unit=other_unit)
    other_policy = ChangePolicy.objects.create(
        title="Other Unit Policy",
        unit=other_unit,
        owner=other_owner,
        code="POL-OTHER-1",
        revision=1,
        mode="OBSERVE",
        valid_from=timezone.now() - timedelta(days=1),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=5,
        preconditions="Check",
        test_plan="Test",
        rollback_plan="Rollback",
        review_due=timezone.localdate() + timedelta(days=30),
    )
    other_policy.allowed_nodes.add(other_app.topology_node)
    app = Application.objects.create(name="Scoped Policy Target", description="App", unit=unit)
    start = timezone.now() + timedelta(days=1)
    client.force_login(s["actor"])

    # Cannot reference another unit's policy on create.
    resp = client.post(
        "/api/v1/management/changes/",
        {
            "title": "Cross unit policy",
            "description": "Desc",
            "operational_class": "STANDARD",
            "policy": str(other_policy.pk),
            "unit": str(unit.pk),
            "owner": s["actor"].pk,
            "requester": s["actor"].pk,
            "change_type": str(reference(ReferenceValueKind.CHANGE_TYPE, "STANDARD").pk),
            "planned_start": start.isoformat(),
            "planned_end": (start + timedelta(hours=1)).isoformat(),
            "likelihood": 1,
            "target_nodes": [str(app.topology_node.pk)],
        },
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert "policy" in resp.json()["error"]["detail"]

    # Simulate a stored policy outside the caller's visible(user, ChangePolicy) scope
    # (e.g., restricted visibility or active unit scope mismatch) while another policy is visible.
    policy = make_policy(s, unit, mode="OBSERVE")
    visible_other_policy = ChangePolicy.objects.create(
        title="Visible Alternate Policy",
        unit=unit,
        owner=s["actor"],
        code="POL-ALT-1",
        revision=1,
        mode="OBSERVE",
        valid_from=timezone.now() - timedelta(days=1),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=5,
        preconditions="Check",
        test_plan="Test",
        rollback_plan="Rollback",
        review_due=timezone.localdate() + timedelta(days=30),
    )
    change = _make_draft_change(
        unit,
        s["actor"],
        title="Standard change",
        description="Standard change description",
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="Passed",
    )
    change_editor_role = _role_with(
        "CHG_EDIT_NO_POL",
        [
            "governance.changes.read",
            "governance.changes.update",
            "portfolio.products.read",
            "portfolio.services.read",
            "portfolio.applications.read",
            "portfolio.configuration_items.read",
        ],
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=change_editor_role, unit=unit)
    client.force_login(editor)

    visible_only_alt = ChangePolicy.objects.filter(pk=visible_other_policy.pk)
    with patch("governance.services.service_management.visible", return_value=visible_only_alt):
        # API GET redacts unreadable policy UUID to None.
        api_url = f"/api/v1/management/changes/{change.pk}/"
        got = client.get(api_url)
        assert got.status_code == 200
        payload = got.json()
        assert payload["policy"] is None

        # API PUT echoing policy=None (as returned by GET) succeeds and preserves stored policy.
        put_body = {
            "external_reference": payload["external_reference"],
            "title": "Updated via API PUT",
            "description": payload["description"],
            "operational_class": "STANDARD",
            "policy": None,
            "precondition_evidence": payload["precondition_evidence"],
            "test_evidence": payload["test_evidence"],
            "emergency_reason": "",
            "review_due": None,
            "glpi_url": "",
            "unit": payload["unit"],
            "owner": payload["owner"],
            "requester": payload["requester"],
            "change_type": payload["change_type"],
            "planned_start": payload["planned_start"],
            "planned_end": payload["planned_end"],
            "likelihood": payload["likelihood"],
            "target_nodes": payload["target_nodes"],
        }
        put_resp = client.put(api_url, put_body, content_type="application/json")
        assert put_resp.status_code == 200, put_resp.content
        assert put_resp.json()["policy"] is None
        change.refresh_from_db()
        assert change.title == "Updated via API PUT"
        assert change.policy_id == policy.pk

        # API PATCH omitting policy preserves stored policy.
        patch_resp = client.patch(
            api_url, {"title": "Updated via API PATCH"}, content_type="application/json"
        )
        assert patch_resp.status_code == 200, patch_resp.content
        change.refresh_from_db()
        assert change.title == "Updated via API PATCH"
        assert change.policy_id == policy.pk

        # API PATCH attempting to replace an unreadable policy with another visible policy is refused (403).
        replace_resp = client.patch(
            api_url, {"policy": str(visible_other_policy.pk)}, content_type="application/json"
        )
        assert replace_resp.status_code == 403
        change.refresh_from_db()
        assert change.policy_id == policy.pk

        # HTML GET hides policy field completely (no policy code or title leaked).
        html_url = reverse("management:change-edit", args=[change.pk])
        html_get = client.get(html_url)
        assert html_get.status_code == 200
        assert "policy" not in html_get.context["form"].fields
        html_body = html_get.content.decode()
        assert policy.code not in html_body
        assert policy.title not in html_body

        # HTML POST succeeds, updates title, and preserves stored policy.
        form = html_get.context["form"]
        post_data = {}
        for name in form.fields:
            value = form[name].value()
            if hasattr(value, "strftime"):
                value = value.strftime("%Y-%m-%dT%H:%M")
            post_data[name] = "" if value is None else value
        post_data["title"] = "Updated via HTML POST"
        html_post = client.post(html_url, post_data)
        assert html_post.status_code == 302, getattr(html_post.context.get("form"), "errors", None)
        change.refresh_from_db()
        assert change.title == "Updated via HTML POST"
        assert change.policy_id == policy.pk


# ---------------------------------------------------------------------------
# Releases hardening tests
# ---------------------------------------------------------------------------


def test_release_execution_and_deployment_state_enforce_execute_cap_per_unit(
    client, release_setup, unit, other_unit, user_factory
):
    from governance.release_api import scoped

    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    release_dispatch_helper(op)
    release_callback_helper(op)

    # User can read releases in BOTH units, but only has release_execution.read in other_unit.
    rel_read = _role_with("REL_READ_ONLY", ["governance.releases.read", "portfolio.versions.read"])
    exec_read = _role_with("EXEC_READ_ONLY", ["governance.release_execution.read"])
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=rel_read, unit=unit)
    RoleAssignment.objects.create(user=user, role=rel_read, unit=other_unit)
    RoleAssignment.objects.create(user=user, role=exec_read, unit=other_unit)

    assert not scoped(user, ReleaseExecution).filter(pk=op.pk).exists()
    assert not scoped(user, DeploymentState).filter(target_environment=s["target"]).exists()

    client.force_login(user)
    exec_list = client.get("/api/v1/management/releases/executions/").json()
    assert exec_list["results"] == []
    state_list = client.get("/api/v1/management/releases/deployment-states/?all_destinations=true").json()
    assert state_list["results"] == []


def test_release_stage_execute_api_redacts_unreadable_executor(client, release_setup):
    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])

    role = s["actor"].role_assignments.get().role
    role.capabilities.remove(*Capability.objects.filter(code__startswith="operation.release_executors."))
    role.capabilities.remove(*Capability.objects.filter(code__startswith="settings.integrations."))
    actor = type(s["actor"]).objects.get(pk=s["actor"].pk)

    client.force_login(actor)
    resp = client.post(f"/api/v1/management/releases/stages/{s['stage'].pk}/execute/")
    assert resp.status_code == 202, resp.content
    assert resp.json()["executor"] is None


def test_release_edit_record_enforces_unit_level_update_on_get(
    client, release_setup, unit, other_unit, user_factory
):
    s = release_setup
    read_role = _role_with(
        "REL_R_UNIT",
        [
            "governance.releases.read",
            "portfolio.versions.read",
            "portfolio.products.read",
            "portfolio.services.read",
        ],
    )
    write_role = _role_with(
        "REL_W_OTHER",
        [
            "governance.releases.read",
            "governance.releases.update",
            "portfolio.versions.read",
            "portfolio.products.read",
            "portfolio.services.read",
        ],
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=read_role, unit=unit)
    RoleAssignment.objects.create(user=user, role=write_role, unit=other_unit)

    client.force_login(user)
    # Can view unit A's release, cannot open unit A's edit form with unit B's update grant.
    assert (
        client.get(reverse("management:release-record", args=["releases", s["release"].pk])).status_code
        == 200
    )
    assert (
        client.get(reverse("management:release-edit", args=["releases", s["release"].pk])).status_code == 403
    )


def test_release_project_create_enforces_permissions_on_get_and_hides_link(
    client, release_setup, unit, user_factory
):
    s = release_setup
    reader_role = _role_with(
        "VER_READ_ONLY",
        ["portfolio.versions.read", "portfolio.products.read", "governance.releases.read"],
    )
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=reader_role, unit=unit)

    client.force_login(reader)
    detail = client.get(reverse("management:release-record", args=["versions", s["new"].pk]))
    assert detail.status_code == 200
    assert detail.context["new_project_url"] == ""
    assert client.get(reverse("management:release-project-create", args=[s["new"].pk])).status_code == 403


def test_release_reassign_and_target_confirm_reject_unauthorized_before_object_lookup(
    client, release_setup, unit, user_factory
):
    s = release_setup
    reader_role = _role_with(
        "REL_READ_ENUM",
        [
            "governance.releases.read",
            "portfolio.versions.read",
            "portfolio.products.read",
            "portfolio.services.read",
        ],
    )
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=reader_role, unit=unit)
    client.force_login(reader)

    # Nonexistent user ID must be refused by permission check (not 404/400 — no active-user enumeration).
    html_reassign = client.post(
        reverse("management:release-action", args=["releases", s["release"].pk, "reassign-owner"]),
        {"assignee": "99999999", "reason": "Probe"},
    )
    assert refused_post(html_reassign)
    assert (
        client.post(
            f"/api/v1/management/releases/{s['release'].pk}/reassign-owner/",
            {"assignee": 99999999, "reason": "Probe"},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Nonexistent version UUID on target baseline confirm must be refused by permission check (not 404).
    fake_uuid = str(uuid4())
    html_confirm = client.post(
        reverse("management:release-action", args=["targets", s["target"].pk, "confirm"]),
        {"version": fake_uuid, "notes": "Probe"},
    )
    assert refused_post(html_confirm)
    assert (
        client.post(
            f"/api/v1/management/releases/targets/{s['target'].pk}/confirm/",
            {"version": fake_uuid, "notes": "Probe"},
            content_type="application/json",
        ).status_code
        == 403
    )


def test_release_edit_preserves_hidden_m2m_relations_and_stage_hidden_change(
    client, release_setup, unit, user_factory
):
    s = release_setup
    supplier = Supplier.objects.create(legal_name="Vendor SA")
    contract = Contract.objects.create(
        number="CTR-001",
        year=2026,
        object="Support Contract",
        unit=unit,
        supplier=supplier,
    )
    risk = GovernanceRisk.objects.create(
        code="RSK-REL-1",
        title="Release risk",
        description="Risk description",
        unit=unit,
        owner=s["actor"],
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        probability=2,
        impact=3,
        residual_probability=2,
        residual_impact=3,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    s["release"].contracts.add(contract)
    s["release"].risks.add(risk)

    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].save()

    # Editor can manage releases & stages, but has NO read access to contracts, governance risks, or changes.
    rel_only_role = _role_with(
        "REL_EDIT_NO_AUX",
        [
            "governance.releases.read",
            "governance.releases.update",
            "governance.releases.approve",
            "governance.release_execution.read",
            "governance.release_execution.execute",
            "operation.release_executors.read",
            "portfolio.versions.read",
            "portfolio.products.read",
            "portfolio.services.read",
        ],
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=rel_only_role, unit=unit)
    client.force_login(editor)

    # API PUT on release omits hidden contracts/risks: they MUST be preserved.
    put_rel = client.put(
        f"/api/v1/management/releases/{s['release'].pk}/",
        {
            "code": s["release"].code,
            "title": "Updated Release Title",
            "unit": str(unit.pk),
            "owner": s["release"].owner_id,
            "justification": s["release"].justification,
            "notes": "Updated notes",
            "acceptance_criteria": s["release"].acceptance_criteria,
            "communication": s["release"].communication,
            "deployment_plan": s["release"].deployment_plan,
            "rollback_plan": s["release"].rollback_plan,
            "risks": [],
            "contracts": [],
            "continuity_plans": [],
            "evidence": [],
        },
        content_type="application/json",
    )
    assert put_rel.status_code == 200, put_rel.content
    assert list(s["release"].contracts.values_list("pk", flat=True)) == [contract.pk]
    assert list(s["release"].risks.values_list("pk", flat=True)) == [risk.pk]

    # API PUT on stage sends change=null (as returned by redacted GET): hidden change MUST be preserved.
    put_stage = client.put(
        f"/api/v1/management/releases/stages/{s['stage'].pk}/",
        {
            "release": str(s["release"].pk),
            "position": s["stage"].position,
            "title": "Updated Stage Title",
            "target": str(s["target"].pk),
            "executor": str(s["executor"].pk),
            "change": None,
            "planned_start": s["stage"].planned_start.isoformat(),
            "planned_end": s["stage"].planned_end.isoformat(),
            "required": True,
            "acceptance_owner": None,
            "activation_required": False,
            "support_changed": False,
            "support_instructions": "",
        },
        content_type="application/json",
    )
    assert put_stage.status_code == 200, put_stage.content
    s["stage"].refresh_from_db()
    assert s["stage"].change_id == change.pk

    # HTML edit_form disables unreadable change field and preserves it on POST.
    stage_edit_url = reverse("management:release-edit", args=["stages", s["stage"].pk])
    get_form = client.get(stage_edit_url)
    assert get_form.status_code == 200
    stage_form = get_form.context["form"]
    assert stage_form.fields["change"].disabled is True
    assert stage_form.initial["change"] is None
    assert change.title not in get_form.content.decode()

    stage_post_data = {}
    for name in stage_form.fields:
        if stage_form.fields[name].disabled:
            continue
        value = stage_form[name].value()
        if hasattr(value, "strftime"):
            value = value.strftime("%Y-%m-%dT%H:%M")
        if isinstance(value, bool):
            if value:
                stage_post_data[name] = "on"
            continue
        stage_post_data[name] = "" if value is None else value
    stage_post_data["title"] = "HTML Updated Stage Title"
    post_stage = client.post(stage_edit_url, stage_post_data)
    assert post_stage.status_code == 302, getattr(post_stage.context.get("form"), "errors", None)
    s["stage"].refresh_from_db()
    assert s["stage"].title == "HTML Updated Stage Title"
    assert s["stage"].change_id == change.pk


def test_release_executor_api_put_preserves_secret_blocks_unit_drift_and_clears_manual_secret(
    client, release_setup, unit, other_unit, user_factory
):
    s = release_setup
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    original_secret = s["executor"].secret
    # PUT with blank secret preserves existing secret.
    put_resp = client.put(
        f"/api/v1/management/releases/executors/{s['executor'].pk}/",
        {
            "name": "Renamed Executor",
            "unit": str(unit.pk),
            "manual": False,
            "endpoint": s["executor"].endpoint,
            "secret": "",
            "enabled": True,
            "timeout_minutes": 45,
            "protocol_version": 1,
            "supports_activation": False,
        },
        content_type="application/json",
    )
    assert put_resp.status_code == 200, put_resp.content
    s["executor"].refresh_from_db()
    assert s["executor"].name == "Renamed Executor"
    assert s["executor"].secret == original_secret

    # Unit drift blocked while referenced by a ReleaseStage.
    drift_resp = client.patch(
        f"/api/v1/management/releases/executors/{s['executor'].pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )
    assert drift_resp.status_code == 400
    s["executor"].refresh_from_db()
    assert s["executor"].unit_id == unit.pk

    # Switching to manual clears endpoint and secret.
    manual_resp = client.patch(
        f"/api/v1/management/releases/executors/{s['executor'].pk}/",
        {"manual": True},
        content_type="application/json",
    )
    assert manual_resp.status_code == 200, manual_resp.content
    s["executor"].refresh_from_db()
    assert s["executor"].manual is True
    assert s["executor"].endpoint == ""
    assert s["executor"].secret == ""


def test_release_draft_blocks_unit_drift_when_stages_exist(release_setup, other_unit):
    s = release_setup
    s["release"].unit = other_unit
    with pytest.raises(ValidationError) as exc:
        s["release"].full_clean()
    assert "unit" in exc.value.message_dict


def test_activation_rejects_insecure_callback_url_and_missing_state_row(release_setup, settings):
    s = release_setup
    s["executor"].protocol_version = 2
    s["executor"].supports_activation = True
    s["executor"].save()
    s["stage"].activation_required = True
    s["stage"].acceptance_owner = s["reviewer"]
    s["stage"].save()
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    release_dispatch_helper(op)
    release_callback_helper(op)
    accept_stage(actor=s["reviewer"], stage=s["stage"], notes="Functional acceptance ok")

    settings.RELEASE_CALLBACK_BASE_URL = "http://insecure.example"
    with pytest.raises(ValidationError, match="HTTPS"):
        start_activation(actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Go live")

    settings.RELEASE_CALLBACK_BASE_URL = "https://govtic.example"
    activation = start_activation(actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Go live")
    # Remove DeploymentState rows to simulate corrupted/missing state during callback.
    DeploymentState.objects.filter(target_environment=s["target"]).delete()
    data = {
        "schema_version": 2,
        "operation_id": str(activation.pk),
        "event_id": "act-missing-row",
        "sequence": 1,
        "status": "SUCCEEDED",
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item["version_id"],
                "status": "SUCCEEDED",
                "evidence": "Activated",
            }
            for item in activation.payload["items"]
        ],
    }
    with pytest.raises(ValidationError):
        finish_activation(activation, data, actor=s["actor"])


def test_release_callback_invalid_timestamp_logs_security_event_and_manual_dispatch_rejected(
    client, release_setup
):
    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    release_dispatch_helper(op)

    with patch("integrations.release_transport.security_event") as mock_event:
        resp = client.post(
            reverse("release-callback", args=[op.pk]),
            data=b"{}",
            content_type="application/json",
            HTTP_X_GOVTIC_TIMESTAMP=str(int(time.time()) - 1000),
            HTTP_X_GOVTIC_SIGNATURE="sha256=deadbeef",
        )
    assert resp.status_code == 401
    mock_event.assert_called_once()
    assert mock_event.call_args.args[0] == "RELEASE_SIGNATURE_REJECTED"

    # Manual executor cannot be dispatched via queued validation.
    manual_exec = ReleaseExecutor.objects.create(name="Manual Op", unit=s["target"].unit, manual=True)
    fake_op = ReleaseExecution(
        stage=s["stage"],
        executor=manual_exec,
        action="DEPLOY",
        requested_by=s["actor"],
    )
    with pytest.raises(ValidationError, match="Manual executors"):
        _validate_queued_execution(fake_op, resolve_dns=False)


def test_schedule_releases_locks_and_is_idempotent_on_expired_stage(release_setup):
    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    past = timezone.now() - timedelta(hours=2)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(
        planned_start=past - timedelta(hours=1),
        planned_end=past,
    )
    schedule_releases()
    s["stage"].refresh_from_db()
    assert s["stage"].state == ReleaseStage.State.BLOCKED
    first_updated_at = s["stage"].updated_at

    # Running again must be idempotent (no redundant save).
    schedule_releases()
    s["stage"].refresh_from_db()
    assert s["stage"].updated_at == first_updated_at
