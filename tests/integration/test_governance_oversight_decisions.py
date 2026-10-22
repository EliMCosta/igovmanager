from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, BackgroundJob, Notification, OrganizationUnit, Role
from core.review import notify
from governance.forms import ServiceForm
from governance.models import (
    Application,
    ChangeAssessment,
    ChangeStatus,
    ConfigurationItem,
    Criticality,
    GovernanceRisk,
    ICTStrategicObjective,
    ObjectiveStatus,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    Service,
    ServiceType,
    TopologyEdge,
)
from governance.services.oversight import assess_change, decide_change, return_change
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.governance_oversight import join_change_board
from tests.support.governance_oversight import reference as reference
from tests.support.planning_helpers import planned_objective as planned_objective
from tests.support.planning_workspace import planning_case as planning_case


@pytest.mark.django_db
def test_change_workflow_appears_once_in_personal_tasks(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-INBOX",
        title="Change in the inbox",
        description="Change in preparation.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )

    tasks = collect_open_responsibilities(owner, raw_domain="mudancas")["tasks"]

    assert [item["url"] for item in tasks] == [reverse("management:change-detail", args=[change.pk])]
    assert tasks[0]["state"] == "Assess impact and submit"


@pytest.mark.django_db
def test_admin_manages_units_responsibles_and_selection_values(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = client.post(
        reverse("management:unit-create"),
        {"code": "sec", "name": "Executive Secretariat", "active": True},
    )
    assert response.status_code == 302
    unit = OrganizationUnit.objects.get(code="SEC")

    response = client.post(
        reverse("management:responsible-create"),
        {
            "username": "maria.owner",
            "first_name": "Maria",
            "last_name": "Manager",
            "email": "maria@example.gov.br",
            "is_active": True,
        },
    )
    assert response.status_code == 302
    responsible = admin.__class__.objects.get(username="maria.owner")
    assert not responsible.has_usable_password()

    response = client.post(
        reverse("management:reference-value-create"),
        {
            "kind": ReferenceValueKind.BUSINESS_CAPABILITY,
            "code": "ATENDIMENTO",
            "label": "Citizen services",
            "description": "",
            "sort_order": 10,
            "active": True,
        },
    )
    assert response.status_code == 302
    assert ReferenceValue.objects.filter(code="ATENDIMENTO").exists()
    form = ServiceForm()
    assert responsible in form.fields["owner"].queryset
    assert unit in form.fields["unit"].queryset
    assert client.get(reverse("management:reference-data")).status_code == 200


@pytest.mark.django_db
def test_risk_scores_and_objective_rules(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    objective = ICTStrategicObjective(
        code="OBJ-1",
        unit=unit,
        status=ObjectiveStatus.ACHIEVED,
        progress_percent=90,
    )
    with pytest.raises(ValidationError):
        objective.full_clean()
    objective.status = ObjectiveStatus.ACTIVE
    objective.full_clean()
    objective = planned_objective(
        code="OBJ-1",
        unit=unit,
        owner=owner,
        title="Increase resilience",
        description="Institutional objective",
        target_description="All critical services tested",
    )

    risk = GovernanceRisk.objects.create(
        code="R-1",
        title="Prolonged unavailability",
        description="Simultaneous failure",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        unit=unit,
        owner=owner,
        probability=5,
        impact=5,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Deploy redundancy.",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert risk.inherent_score == 25
    assert risk.inherent_level == "Critical"
    assert risk.residual_score == 6
    assert risk.residual_level == "Medium"
    client.force_login(owner)
    assert client.get(reverse("management:governance-overview")).status_code == 200
    assert client.get(reverse("management:objective-detail", args=[objective.pk])).status_code == 200
    assert client.get(reverse("management:risk-detail", args=[risk.pk])).status_code == 200


@pytest.mark.django_db
def test_plan_revision_recorder_is_reassigned_within_the_appraisal_body(planning_case, user_factory):  # noqa: F811
    from governance.models import GovernanceBody, PlanningCycle
    from governance.services.planning import reassign_decision_recorder, submit_plan_revision

    manager, approver, cycle, _foundation, _need, revision, _action = planning_case
    appraisal_body = GovernanceBody.objects.create(
        code="CGTIC-APRECIACAO",
        name="Appraisal committee",
        mandate="Appraise the draft plan.",
        chair=approver,
    )
    PlanningCycle.objects.filter(pk=cycle.pk).update(appraisal_body=appraisal_body)
    submit_plan_revision(revision, manager, approver)
    approval_member = user_factory(role=Role.GOVERNANCE_MANAGER)
    revision.plan.approval_body.members.add(approval_member)
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER)
    appraisal_body.members.add(replacement)

    # In APPRAISAL the recorder must come from the appraisal body, not the approval body.
    with pytest.raises(ValidationError, match="belong to the selected governance body"):
        reassign_decision_recorder(revision, manager, approval_member, reason="Recorder on vacation")
    reassign_decision_recorder(revision, manager, replacement, reason="Recorder on vacation")

    revision.refresh_from_db()
    assert revision.state == "APPRAISAL"
    assert revision.decision_recorder == replacement
    assert Notification.objects.filter(
        recipient=replacement,
        dedup_key__startswith=f"planning-recorder-reassigned:{revision.pk}:",
        message="Recorder on vacation",
    ).exists()
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PLANNING_RECORDER_REASSIGN",
        object_id=str(revision.pk),
        metadata__reason="Recorder on vacation",
    ).exists()


@pytest.mark.django_db
def test_workflow_notifications_are_idempotent(user_factory):
    recipient = user_factory(role=Role.VIEWER)
    kwargs = {
        "recipient": recipient,
        "key": "workflow:test:stable-key",
        "title": "Assigned item",
        "message": "Review the item.",
        "link": "/manage/tasks/",
    }

    first = notify(**kwargs)
    second = notify(**kwargs)

    assert first.pk == second.pk
    assert Notification.objects.filter(dedup_key=kwargs["key"]).count() == 1
    assert BackgroundJob.objects.filter(unique_key=f"email:{kwargs['key']}").count() == 1


@pytest.mark.django_db
def test_notify_skips_inactive_recipient(user_factory):
    recipient = user_factory(role=Role.VIEWER)
    recipient.is_active = False
    recipient.save(update_fields=["is_active"])

    result = notify(
        recipient=recipient,
        key="workflow:test:inactive-recipient",
        title="Assigned item",
        message="Review the item.",
        link="/manage/tasks/",
    )

    assert result is None
    assert not Notification.objects.filter(dedup_key="workflow:test:inactive-recipient").exists()


@pytest.mark.django_db
def test_notify_skips_self_notification_when_actor_matches_recipient(user_factory):
    user = user_factory(role=Role.VIEWER)

    result = notify(
        recipient=user,
        key="workflow:test:self-notify",
        title="Assigned item",
        message="Review the item.",
        link="/manage/tasks/",
        actor=user,
    )

    assert result is None
    assert not Notification.objects.filter(dedup_key="workflow:test:self-notify").exists()


@pytest.mark.django_db
def test_change_assessment_snapshots_blast_radius_and_requires_independent_decision(
    client, unit, user_factory
):
    assessor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    business = Service.objects.create(
        name="Digital service desk",
        service_type=ServiceType.BUSINESS,
        description="Critical service",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    component = ConfigurationItem.objects.create(
        name="Load balancer",
        description="Component",
        unit=unit,
    )
    TopologyEdge.objects.create(
        source=business.topology_node,
        target=component.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-100",
        title="Update load balancer",
        description="Change recorded in GLPI.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=assessor,
        requester=assessor,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=3,
    )
    change.target_nodes.add(component.topology_node)
    join_change_board(unit, approver)
    assess_change(change, assessor, approver)
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED
    assert change.impact_score == 5
    assert change.risk_score == 15
    assert change.impact_snapshot["services"][0]["label"] == "Digital service desk"
    return_change(change, approver, reason="Reassess the technical scope of the change.")
    change.refresh_from_db()
    change.target_nodes.clear()
    change.target_nodes.add(component.topology_node)
    assess_change(change, assessor, approver)
    with pytest.raises(ValidationError):
        decide_change(change, assessor, approve=True, notes="Approve")
    decide_change(change, approver, approve=True, notes="Risk accepted by the committee.")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED
    assert change.decision_by == approver
    with transaction.atomic(), pytest.raises(ValidationError):
        change.target_nodes.clear()
    client.force_login(assessor)
    assert client.get(reverse("management:change-detail", args=[change.pk])).status_code == 200


@pytest.mark.django_db
def test_change_cancel_allowed_before_approval_and_destroy_blocked_past_draft(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    target = Application.objects.create(name="Target application", description="Application", unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-CANCEL",
        title="Change to cancel",
        description="Change never approved.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(target.topology_node)
    join_change_board(unit, reviewer)
    assess_change(change, owner, reviewer)
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED

    client.force_login(owner)
    blocked = client.delete(f"/api/v1/management/changes/{change.pk}/")
    assert blocked.status_code == 403
    assert ChangeAssessment.objects.filter(pk=change.pk).exists()

    cancelled = client.post(
        f"/api/v1/management/changes/{change.pk}/cancel/",
        {"reason": "Scope cancelled before approval."},
        content_type="application/json",
    )
    assert cancelled.status_code == 200
    change.refresh_from_db()
    assert change.status == ChangeStatus.CANCELLED

    still_blocked = client.delete(f"/api/v1/management/changes/{change.pk}/")
    assert still_blocked.status_code == 403


@pytest.mark.django_db
def test_governance_decision_final_states_lock_and_destroy_blocked_past_open(client, unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-O1",
        name="Governance Committee",
        unit=unit,
        mandate="Direct and oversee the GRC system.",
        chair=manager,
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-O1",
        title="Test decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve policy change.",
        rationale="Need identified in an audit.",
        owner=manager,
        status=DecisionStatus.OPEN,
    )

    client.force_login(manager)
    # Status is the source of truth and is read-only on the plain endpoint; a PATCH is a no-op.
    ignored_patch = client.patch(
        f"/api/v1/governance/decisions/{decision.pk}/",
        {"status": DecisionStatus.IMPLEMENTED},
        content_type="application/json",
    )
    assert ignored_patch.status_code == 200
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.OPEN

    implement = client.post(
        f"/api/v1/governance/decisions/{decision.pk}/implement/",
        {"evidence_url": "https://example.gov.br/ata.pdf"},
        content_type="application/json",
    )
    assert implement.status_code == 200, implement.content
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.IMPLEMENTED

    reopen = client.post(
        f"/api/v1/governance/decisions/{decision.pk}/cancel/",
        {"reason": "Improper reopening attempt."},
        content_type="application/json",
    )
    assert reopen.status_code == 400
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.IMPLEMENTED

    blocked = client.delete(f"/api/v1/governance/decisions/{decision.pk}/")
    assert blocked.status_code == 403
    assert GovernanceDecision.objects.filter(pk=decision.pk).exists()


@pytest.mark.django_db
def test_read_only_auditor_finds_the_history_of_a_decision(client, unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-H1", name="Committee", unit=unit, mandate="Oversee GRC.", chair=manager
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-H1",
        title="Traced decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve.",
        rationale="Audit need.",
        owner=manager,
        status=DecisionStatus.OPEN,
    )

    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:decision-detail", args=[decision.pk]))
    assert page.status_code == 200
    assert f"?object={decision.pk}&amp;type=governance.governancedecision" in page.content.decode()


@pytest.mark.django_db
def test_cancel_decision_requires_reason_and_edit_locks_both_terminal_states(client, unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision
    from governance.services.oversight import cancel_decision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-O2",
        name="Governance Committee",
        unit=unit,
        mandate="Direct and oversee the GRC system.",
        chair=manager,
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-O2",
        title="Test decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve policy change.",
        rationale="Need identified in an audit.",
        owner=manager,
        status=DecisionStatus.OPEN,
    )

    with pytest.raises(ValidationError, match="reason"):
        cancel_decision(decision, manager, reason="")

    cancelled = cancel_decision(decision, manager, reason="Priority revised.")
    assert cancelled.status == DecisionStatus.CANCELLED
    assert cancelled.status_note == "Priority revised."
    assert AuditEvent.objects.filter(action="WORKFLOW_CANCEL", object_id=str(decision.pk)).exists()

    with pytest.raises(ValidationError, match="open decisions"):
        cancel_decision(cancelled, manager, reason="New attempt.")

    client.force_login(manager)
    response = client.get(reverse("management:decision-edit", args=[cancelled.pk]))
    assert response.status_code == 403
    response = client.patch(
        f"/api/v1/governance/decisions/{cancelled.pk}/",
        {"decision": "Rewritten after closure."},
        content_type="application/json",
    )
    assert response.status_code == 403
    cancelled.refresh_from_db()
    assert cancelled.decision == "Approve policy change."


@pytest.mark.django_db
def test_governance_api_is_scoped_by_unit(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    hidden_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    GovernanceRisk.objects.create(
        code="VISIBLE",
        title="Visible",
        description="In scope",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=unit,
        owner=owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    GovernanceRisk.objects.create(
        code="HIDDEN",
        title="Hidden",
        description="Out of scope",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=other_unit,
        owner=hidden_owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    client.force_login(owner)
    response = client.get("/api/v1/management/risks/")
    assert response.status_code == 200
    assert {item["code"] for item in response.json()["results"]} == {"VISIBLE"}


@pytest.mark.django_db
def test_change_api_uses_submit_and_terminal_decision_actions(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    target = Application.objects.create(
        name="Application affected by the change",
        description="Application",
        unit=unit,
    )
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-API-1",
        title="Update through the API",
        description="Change with an explicit decision.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=author,
        requester=author,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(target.topology_node)
    join_change_board(unit, reviewer)
    client.force_login(author)

    direct_state = client.patch(
        f"/api/v1/management/changes/{change.pk}/",
        {"status": ChangeStatus.APPROVED},
        content_type="application/json",
    )
    assert direct_state.status_code == 200
    change.refresh_from_db()
    assert change.status == ChangeStatus.DRAFT

    submitted = client.post(
        f"/api/v1/management/changes/{change.pk}/submit/",
        {"reviewer": str(reviewer.pk)},
        content_type="application/json",
    )
    assert submitted.status_code == 200
    assert submitted.json()["status"] == ChangeStatus.ASSESSED

    client.force_login(reviewer)
    missing_reason = client.post(
        f"/api/v1/management/changes/{change.pk}/reject/",
        {"notes": ""},
        content_type="application/json",
    )
    assert missing_reason.status_code == 400
    rejected = client.post(
        f"/api/v1/management/changes/{change.pk}/reject/",
        {"notes": "Window incompatible with the critical period."},
        content_type="application/json",
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == ChangeStatus.REJECTED


@pytest.mark.django_db
@pytest.mark.parametrize("invalid_owner", ["inactive", "other_unit"])
def test_decision_owner_must_be_active_and_read_the_decision_unit(
    client, unit, other_unit, user_factory, invalid_owner
):
    from governance.models import GovernanceBody, GovernanceDecision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner = user_factory(
        role=Role.GOVERNANCE_MANAGER, unit=other_unit if invalid_owner == "other_unit" else unit
    )
    if invalid_owner == "inactive":
        owner.is_active = False
        owner.save(update_fields=["is_active"])
    body = GovernanceBody.objects.create(
        code="OWN", name="Owner check", unit=unit, mandate="Check", chair=manager
    )
    payload = {
        "reference": "OWN-1",
        "title": "Owner check",
        "unit": str(unit.pk),
        "decision_body": str(body.pk),
        "decided_on": str(timezone.localdate()),
        "decision": "Implement policy",
        "rationale": "Review",
    }
    client.force_login(manager)
    url = "/api/v1/governance/decisions/"
    refused = client.post(url, {**payload, "owner": owner.pk}, content_type="application/json")
    assert refused.status_code == 400 and "owner" in refused.json()["error"]["detail"]
    created = client.post(url, {**payload, "owner": manager.pk}, content_type="application/json")
    assert created.status_code == 201
    reassigned = client.patch(
        f"{url}{created.json()['id']}/", {"owner": owner.pk}, content_type="application/json"
    )
    assert reassigned.status_code == 400 and "owner" in reassigned.json()["error"]["detail"]
    assert GovernanceDecision.objects.get(pk=created.json()["id"]).owner_id == manager.pk
