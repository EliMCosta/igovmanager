from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from core.models import AuditEvent, Role
from governance.models import (
    GovernanceRisk,
    GovernanceRiskAssessment,
    RiskAssessmentDecision,
    RiskPolicy,
    RiskPolicyState,
    RiskResponse,
    RiskStatus,
)
from governance.services.risks import (
    approve_risk_policy,
    ensure_risk_treatment_owner,
    record_risk_snapshot,
)
from tests.support.client import without_analysis
from tests.support.risk_governance import create_risk as create_risk
from tests.support.risk_governance import reference as reference
from tests.support.risk_governance import risk_payload as risk_payload


@pytest.mark.django_db
def test_risk_policy_approve_supersedes_previous(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    assert RiskPolicy.current().version == 1  # Seeded during database initialization.
    draft = RiskPolicy.objects.create(version=2, notes="Tolerance adjustment.")

    approved = approve_risk_policy(draft, actor)

    assert approved.state == RiskPolicyState.APPROVED
    assert approved.approved_by == actor
    draft.refresh_from_db()
    assert RiskPolicy.current().pk == approved.pk
    assert RiskPolicy.objects.get(version=1).state == RiskPolicyState.SUPERSEDED
    with pytest.raises(ValidationError):
        approve_risk_policy(approved, actor)


@pytest.mark.django_db
def test_future_risk_policy_keeps_the_one_in_effect_until_it_starts(user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    in_effect = RiskPolicy.current()
    starts = timezone.localdate() + timedelta(days=30)
    future = approve_risk_policy(
        RiskPolicy.objects.create(version=2, effective_from=starts, next_review=starts), actor
    )

    in_effect.refresh_from_db()
    assert in_effect.state == RiskPolicyState.APPROVED
    assert RiskPolicy.current().pk == in_effect.pk
    approve_risk_policy(RiskPolicy.objects.create(version=3), actor)
    in_effect.refresh_from_db()
    future.refresh_from_db()
    assert in_effect.state == future.state == RiskPolicyState.SUPERSEDED


def test_risk_schema_describes_computed_response_types():
    schema = SchemaGenerator().get_schema(public=True)
    fields = schema["components"]["schemas"]["GovernanceRisk"]["properties"]
    assert fields["policy_version"]["type"] == "integer"
    assert fields["policy_version"]["nullable"] is True
    assert fields["posture"]["type"] == "object"
    assert fields["latest_assessment"]["nullable"] is True
    assert fields["latest_assessment"]["allOf"] == [{"$ref": "#/components/schemas/GovernanceRiskAssessment"}]


@pytest.mark.django_db
def test_risk_policy_validation_and_immutability(user_factory):
    user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    bad = RiskPolicy(version=2, appetite_level="HIGH", capacity_level="MEDIUM")
    with pytest.raises(ValidationError):
        bad.full_clean()

    draft = RiskPolicy.objects.create(version=3)
    draft.notes = "Still editable."
    draft.save()

    current = RiskPolicy.current()
    current.appetite_level = "MEDIUM"
    with pytest.raises(ValidationError):
        current.save()


@pytest.mark.django_db
def test_record_risk_snapshot_creates_assessment_and_audit_event(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    history = record_risk_snapshot(risk, owner)

    assert history.policy == RiskPolicy.current()
    assert history.residual_probability == risk.residual_probability
    assert AuditEvent.objects.filter(action="RISK_ASSESSED", object_id=str(risk.pk)).exists()


@pytest.mark.django_db
def test_record_risk_snapshot_derives_initial_then_reassessment(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    initial = record_risk_snapshot(risk, owner)
    assert initial.decision == RiskAssessmentDecision.INITIAL

    reassessed = record_risk_snapshot(risk, owner)
    assert reassessed.decision == RiskAssessmentDecision.REASSESSMENT


@pytest.mark.django_db
def test_record_risk_snapshot_derives_treatment_when_treatment_fields_change(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)

    risk.treatment_plan = "Revised mitigation plan."
    risk.full_clean()
    risk.save()
    treated = record_risk_snapshot(risk, owner)

    assert treated.decision == RiskAssessmentDecision.TREATMENT


@pytest.mark.django_db
def test_record_risk_snapshot_derives_closure_on_status_transition(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)

    risk.status = RiskStatus.CLOSED
    risk.full_clean()
    risk.save()
    closed = record_risk_snapshot(risk, owner, rationale="Risk mitigated and closed.")

    assert closed.decision == RiskAssessmentDecision.CLOSURE


@pytest.mark.django_db
def test_record_risk_snapshot_enforces_acceptance_rules(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)

    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner)

    accepted = record_risk_snapshot(
        risk,
        owner,
        rationale="Within the institutional appetite.",
        accepted_until=timezone.localdate() + timedelta(days=180),
    )
    assert accepted.decision == RiskAssessmentDecision.ACCEPTANCE

    # A later snapshot keeps the acceptance terms but not the earlier justification.
    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner)
    fallback = record_risk_snapshot(risk, owner, rationale="Still within the appetite.")
    assert fallback.decision == RiskAssessmentDecision.REASSESSMENT
    assert fallback.accepted_until is not None


@pytest.mark.django_db
def test_record_risk_snapshot_acceptance_terms_change_requires_fresh_rationale(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Within the institutional appetite.",
        accepted_until=timezone.localdate() + timedelta(days=180),
    )

    # Extending the acceptance without a fresh rationale is refused, not silently inherited.
    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner, accepted_until=timezone.localdate() + timedelta(days=365))

    renewed = record_risk_snapshot(
        risk,
        owner,
        rationale="Renewed after a new appetite analysis.",
        accepted_until=timezone.localdate() + timedelta(days=365),
    )
    assert renewed.decision == RiskAssessmentDecision.ACCEPTANCE


@pytest.mark.django_db
def test_risk_assessment_history_is_immutable(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    history = record_risk_snapshot(risk, owner)

    with pytest.raises(ValidationError):
        history.save()
    with pytest.raises(ValidationError):
        history.delete()


def test_governance_risk_assessment_input_serializer_ignores_decision():
    from governance.serializers import GovernanceRiskAssessmentInputSerializer

    serializer = GovernanceRiskAssessmentInputSerializer(
        data={"decision": "MIGRATION", "rationale": "Rationale"}
    )
    assert serializer.is_valid(), serializer.errors
    assert "decision" not in serializer.validated_data


@pytest.mark.django_db
def test_ensure_risk_treatment_owner_guard(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    ensure_risk_treatment_owner(owner, risk, {"residual_impact": 4})
    ensure_risk_treatment_owner(manager, risk, {})
    ensure_risk_treatment_owner(manager, risk, {"residual_impact": risk.residual_impact})
    with pytest.raises(ValidationError, match="Only the person responsible"):
        ensure_risk_treatment_owner(manager, risk, {"residual_impact": 4})


@pytest.mark.django_db
def test_risk_edit_by_non_owner_cannot_change_treatment(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    client.force_login(manager)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(risk, residual_impact=5, rationale="Higher impact."),
    )
    # The form comes back with the error instead of a denial that would discard the typed data.
    assert response.status_code == 200
    assert "Only the person responsible" in str(response.context["form"].errors["response"])
    # The stored owner decides: picking another owner would not clear it.
    assert "owner" not in response.context["form"].errors
    risk.refresh_from_db()
    assert risk.residual_impact == 3

    unchanged = client.post(reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk))
    assert unchanged.status_code == 302


@pytest.mark.django_db
def test_non_owner_edits_an_accepted_risk_without_touching_the_acceptance(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)
    accepted_until = timezone.localdate() + timedelta(days=180)
    record_risk_snapshot(risk, owner, rationale="Within appetite.", accepted_until=accepted_until)

    client.force_login(manager)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        # The form prefills the standing acceptance terms.
        risk_payload(risk, title="Renamed risk", accepted_until=accepted_until.isoformat()),
    )
    assert response.status_code == 302
    api = client.patch(
        f"/api/v1/management/risks/{risk.pk}/", {"title": "Renamed via API"}, content_type="application/json"
    )
    assert api.status_code == 200, api.content
    # Renaming is no reassessment: the audit log keeps it, the assessment history does not.
    assert risk.assessments.count() == 1
    with pytest.raises(ValidationError, match="Only the person responsible"):
        record_risk_snapshot(
            risk, manager, rationale="Extended.", accepted_until=accepted_until + timedelta(days=30)
        )


@pytest.mark.django_db
def test_risk_closure_without_justification_points_at_the_justification_field(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    client.force_login(owner)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk, status=RiskStatus.CLOSED)
    )
    assert response.status_code == 200
    assert "Justify the closure" in str(response.context["form"].errors["rationale"])


@pytest.mark.django_db
def test_risk_form_shows_the_acceptance_review_limit_and_keeps_the_justification_rule(
    client, unit, user_factory
):
    import json

    from core.form_presentation import field_presentation, form_layout
    from core.localization import format_date

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=1, residual_impact=2)
    until = timezone.localdate() + timedelta(days=60)
    record_risk_snapshot(risk, owner, rationale="Within appetite.", accepted_until=until)
    url = reverse("management:risk-edit", args=[risk.pk])
    client.force_login(owner)

    # The review limit shows before saving: the date picker stops at the validity, the hint names it.
    form = client.get(url).context["form"]
    review = form.fields["next_review"]
    assert review.widget.attrs["max"] == until.isoformat()
    assert format_date(until) in review.help_text and "{date}" in review.widget.attrs["data-review-limit"]
    # The status change and its justification share a tab, one under the other.
    names = next(
        [field.name for field in section["fields"]]
        for section in form_layout(form)["sections"]
        if any(field.name == "rationale" for field in section["fields"])
    )
    assert names[names.index("status") + 1] == "rationale"

    shorter = until - timedelta(days=10)
    response = client.post(
        url, risk_payload(risk, accepted_until=shorter.isoformat(), next_review=until.isoformat())
    )
    assert response.status_code == 200
    form = response.context["form"]
    assert form.fields["next_review"].widget.attrs["max"] == shorter.isoformat()
    # Reloaded with the posted values, "changed" still compares with the stored acceptance.
    assert json.loads(field_presentation(form["rationale"])["required_initial"])["accepted_until"] == (
        until.isoformat()
    )


@pytest.mark.django_db
def test_editing_only_the_notes_of_a_risk_records_no_assessment(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner, rationale="Initial analysis.")
    url = reverse("management:risk-edit", args=[risk.pk])

    client.force_login(owner)
    assert not client.get(url).context["form"]["rationale"].value()
    response = client.post(url, risk_payload(risk, observations="Contacts reviewed."))
    assert response.status_code == 302
    assert risk.assessments.count() == 1


@pytest.mark.django_db
def test_changing_the_probability_of_a_risk_requires_a_justification(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner, rationale="Initial analysis.")
    url = reverse("management:risk-edit", args=[risk.pk])

    client.force_login(owner)
    response = client.post(url, risk_payload(risk, probability=3))
    assert response.status_code == 200
    assert response.context["form"].errors["rationale"]
    assert (
        client.post(url, risk_payload(risk, probability=3, rationale="New threat data.")).status_code == 302
    )
    assert risk.assessments.first().rationale == "New threat data."


@pytest.mark.django_db
def test_api_reassessment_of_a_risk_requires_a_justification(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner, rationale="Initial analysis.")
    url = f"/api/v1/management/risks/{risk.pk}/"

    client.force_login(owner)
    refused = client.patch(url, {"probability": 3}, content_type="application/json")
    assert refused.status_code == 400
    assert "Justify the reassessment" in refused.content.decode()
    accepted = client.patch(
        url, {"probability": 3, "rationale": "New data."}, content_type="application/json"
    )
    assert accepted.status_code == 200, accepted.content
    assert risk.assessments.first().rationale == "New data."


@pytest.mark.django_db
def test_risk_form_points_the_owner_rule_at_the_response_and_owner(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    url = reverse("management:risk-create")
    assert "Only the risk owner can record acceptance or treatment." in client.get(url).text

    response = client.post(
        url,
        risk_payload(
            unit=unit.pk,
            owner=owner.pk,
            response=RiskResponse.ACCEPT,
            accepted_until=(timezone.localdate() + timedelta(days=90)).isoformat(),
            rationale="Within appetite.",
        ),
    )
    assert response.status_code == 200
    form = response.context["form"]
    for field in ("response", "owner"):
        assert "Only the person responsible" in str(form.errors[field])
    assert not form.non_field_errors()


@pytest.mark.django_db
def test_risk_create_records_initial_snapshot(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    client.force_login(owner)
    response = client.post(
        reverse("management:risk-create"),
        risk_payload(unit=unit.pk, owner=owner.pk),
    )
    assert response.status_code == 302
    risk = GovernanceRisk.objects.get(code="R-WEB")
    assert without_analysis(response.url) == reverse("management:risk-detail", args=[risk.pk])
    assert (
        GovernanceRiskAssessment.objects.filter(risk=risk, decision=RiskAssessmentDecision.INITIAL).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_risk_detail_hides_refer_button_without_planning_access(client, unit, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    # A role that can see the risk (GOVERNANCE_MANAGE) but has no planning
    # capability must not see the "Register as a demand" referral button.
    viewer_role = AccessRole.objects.create(code="RISK_VIEW_ONLY", name="Risk viewer")
    viewer_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE))
    )
    viewer = user_factory(role=viewer_role, unit=unit)
    client.force_login(viewer)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    assert b"Register as a demand" not in response.content

    # A manager who also holds planning capability sees the button.
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    assert b"Register as a demand" in response.content
    # The owner is named as who acts next, with the stage of the risk.
    from core.forms import person_label

    assert response.context["next_action"]["responsible"] == person_label(owner)
    assert b'class="workflow-stepper"' in response.content
    # A next action without pending items must not render the dict's own items().
    assert b"(&#x27;action&#x27;" not in response.content


@pytest.mark.django_db
def test_policy_author_cannot_approve_it(client, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    draft = RiskPolicy.objects.create(version=2, created_by=author)

    with pytest.raises(ValidationError, match="other than its author"):
        approve_risk_policy(draft, author)
    client.force_login(author)
    page = client.get(reverse("management:risk-policy-list")).text
    assert reverse("management:risk-policy-approve", args=[draft.pk]) not in page
    assert "Another governance manager approves the policy you drafted." in page
    approve_risk_policy(draft, user_factory(role=Role.GOVERNANCE_MANAGER, unit=None))


def matrix_payload(policy, prefix="level_matrix"):
    """The policy form's 5 × 5 grid and its empty tolerance formset, as a browser posts them."""
    return {
        **{f"{prefix}_{cell.replace(',', '_')}": level for cell, level in policy.level_matrix.items()},
        "tolerances-TOTAL_FORMS": "0",
        "tolerances-INITIAL_FORMS": "0",
    }


def _accepted_above_appetite(unit, owner):
    # Residual 3 × 3 (Medium): above the appetite (Low), within capacity and below escalation (High).
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=3, residual_impact=3)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Treating costs more.",
        accepted_until=timezone.localdate() + timedelta(days=90),
    )
    return risk


@pytest.mark.django_db
def test_acceptance_above_appetite_waits_for_another_risk_manager(client, unit, user_factory):
    from core.models import Notification
    from governance.services.risks import risk_next_action
    from work.models import Task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)

    action = risk_next_action(risk, can_act=True)
    assert action["action"] == "Approve the acceptance above the risk appetite"
    assert action["can_act"] is False
    task = Task.objects.get(source_key=f"governance.governancerisk:{risk.pk}:grc-pending")
    assert task.assignee_id is None and task.required_capability_id == "governance.strategy.update"
    assert Notification.objects.filter(recipient=manager, dedup_key__startswith="risk-acceptance:").exists()
    assert not Notification.objects.filter(recipient=owner, dedup_key__startswith="risk-acceptance:").exists()
    risk.status = RiskStatus.MONITORING
    risk.save()
    with pytest.raises(ValidationError, match="needs another risk manager.s approval"):
        record_risk_snapshot(risk, owner, rationale="Monitor it.")

    client.force_login(manager)
    detail = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert detail.context["next_action"]["can_act"] is True
    assert "Above appetite" in detail.text and "Approve acceptance" in detail.text
    assert "Above appetite" in client.get(reverse("management:risk-list")).text
    response = client.post(reverse("management:risk-acceptance-approve", args=[risk.pk]))
    assert response.status_code == 302
    risk.refresh_from_db()
    task.refresh_from_db()
    assert risk.acceptance_approved_by == manager and task.status == "DONE"
    # Deciding settles the request for every risk manager it was sent to.
    assert not Notification.objects.filter(
        dedup_key__startswith=f"risk-acceptance:{risk.pk}:", read_at=None
    ).exists()
    assert record_risk_snapshot(risk, owner, rationale="Monitor it.").status == RiskStatus.MONITORING


@pytest.mark.django_db
def test_risk_form_marks_the_justification_and_validity_rules_before_submit(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    client.force_login(owner)

    created = client.get(reverse("management:risk-create")).text
    assert 'data-required-when="response=ACCEPT"' in created
    assert 'data-required-when="response=ACCEPT status=CLOSED"' in created
    assert created.count("data-required-mark") == 2

    # An edit asks for the justification as soon as an assessed field changes, not before.
    edited = client.get(reverse("management:risk-edit", args=[risk.pk])).text
    assert 'data-required-when="response=ACCEPT"' in edited
    assert re.search(r'data-required-when="(?=[^"]*\bresponse~)(?=[^"]*\bstatus~)', edited)
    assert "response=ACCEPT status=CLOSED" not in edited


@pytest.mark.django_db
def test_owner_starts_monitoring_an_approved_acceptance_without_justifying_again(client, unit, user_factory):
    from governance.services.risks import approve_risk_acceptance, risk_next_action

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    approve_risk_acceptance(risk, manager)
    risk.refresh_from_db()
    detail = reverse("management:risk-detail", args=[risk.pk])
    url = reverse("management:risk-start-monitoring", args=[risk.pk])
    action = risk_next_action(risk, can_act=True)
    assert action["pending"][0].url == f"{detail}#risk-start-monitoring"

    client.force_login(manager)
    assert url not in client.get(detail).text
    assert client.post(url).status_code == 403
    risk.refresh_from_db()
    assert risk.status == RiskStatus.OPEN
    client.force_login(owner)
    assert url in client.get(detail).text

    assert client.post(url).status_code == 302
    risk.refresh_from_db()
    latest = risk.assessments.first()
    assert risk.status == RiskStatus.MONITORING and risk.acceptance_approved_by == manager
    assert latest.rationale == "Treating costs more." and latest.accepted_until is not None
    assert latest.decision == RiskAssessmentDecision.TREATMENT
    assert url not in client.get(detail).text
    # Once monitoring, the move is done: a second post is refused with a message and records nothing.
    count = risk.assessments.count()
    assert client.post(url).status_code == 302
    assert risk.assessments.count() == count


@pytest.mark.django_db
def test_monitoring_starts_only_from_an_open_accepted_risk_awaiting_no_approval(unit, user_factory):
    from governance.services.risks import start_monitoring

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    pending = _accepted_above_appetite(unit, owner)
    with pytest.raises(ValidationError, match="awaits no approval"):
        start_monitoring(pending, owner)
    treated = create_risk(unit, owner, code="R-TREAT")
    with pytest.raises(ValidationError, match="awaits no approval"):
        start_monitoring(treated, owner)


@pytest.mark.django_db
def test_owner_starts_monitoring_an_acceptance_that_needed_no_approval(client, unit, user_factory):
    from governance.services.risks import risk_next_action

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    # Residual 2 × 2 (Low) is within the appetite: the second line has nothing to decide.
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=2, residual_impact=2)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Cheaper to live with.",
        accepted_until=timezone.localdate() + timedelta(days=90),
    )
    detail = reverse("management:risk-detail", args=[risk.pk])
    url = reverse("management:risk-start-monitoring", args=[risk.pk])
    action = risk_next_action(risk, can_act=True)
    assert action["action"] == "Acceptance recorded: move the risk to monitoring"
    assert action["pending"][0].url == f"{detail}#risk-start-monitoring"

    client.force_login(owner)
    assert url in client.get(detail).text
    assert client.post(url).status_code == 302

    risk.refresh_from_db()
    assert risk.status == RiskStatus.MONITORING and risk.acceptance_approved_at is None
    assert risk.assessments.first().rationale == "Cheaper to live with."
    assert url not in client.get(detail).text


@pytest.mark.django_db
def test_an_expired_acceptance_is_renewed_not_moved_to_monitoring(client, unit, user_factory):
    from governance.services.risks import awaits_monitoring, risk_next_action, start_monitoring

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=2, residual_impact=2)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Cheaper to live with.",
        accepted_until=timezone.localdate() + timedelta(days=90),
    )
    # Time passes: the model only records a future validity, so the lapse is set directly.
    GovernanceRiskAssessment.objects.filter(risk=risk).update(
        accepted_until=timezone.localdate() - timedelta(days=1)
    )

    assert not awaits_monitoring(risk)
    with pytest.raises(ValidationError, match="acceptance has expired"):
        start_monitoring(risk, owner)
    action = risk_next_action(risk, can_act=True)
    assert action["action"] == "The acceptance has expired: record a new assessment."
    assert action["pending"][0].url == reverse("management:risk-edit", args=[risk.pk])
    client.force_login(owner)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert reverse("management:risk-start-monitoring", args=[risk.pk]) not in page
    risk.refresh_from_db()
    assert risk.status == RiskStatus.OPEN


@pytest.mark.django_db
@pytest.mark.parametrize("lapse", ["expired acceptance", "lowered tolerance"])
def test_an_accepted_risk_closes_after_its_acceptance_lapsed(client, unit, user_factory, lapse):
    """G21: a closure records the acceptance in force; it is not validated as a fresh acceptance."""
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, next_review=today + timedelta(days=10))
    record_risk_snapshot(risk, owner, rationale="Within appetite.", accepted_until=today + timedelta(days=20))
    if lapse == "expired acceptance":
        GovernanceRiskAssessment.objects.filter(risk=risk).update(accepted_until=today - timedelta(days=5))
        GovernanceRisk.objects.filter(pk=risk.pk).update(next_review=today - timedelta(days=10))
    else:
        approve_risk_policy(
            RiskPolicy.objects.create(
                # Residual 6 (Medium) is above the new capacity; escalation (an external decision) stays off.
                version=2,
                notes="Stricter.",
                appetite_level="LOW",
                capacity_level="LOW",
                escalation_level="CRITICAL",
            ),
            user_factory(role=Role.GOVERNANCE_MANAGER, unit=None),
        )
    risk.refresh_from_db()

    client.force_login(owner)
    url = reverse("management:risk-edit", args=[risk.pk])
    form = client.get(url).context["form"]
    response = client.post(
        url,
        risk_payload(
            risk,
            status=RiskStatus.CLOSED,
            rationale="The asset was decommissioned; the risk no longer exists.",
            accepted_until=str(form["accepted_until"].value()),
            next_review=risk.next_review.isoformat(),
        ),
    )

    assert response.status_code == 302, response.context["form"].errors
    risk.refresh_from_db()
    assert risk.status == RiskStatus.CLOSED
    assert risk.assessments.first().decision == RiskAssessmentDecision.CLOSURE


@pytest.mark.django_db
def test_risk_owner_cannot_approve_their_own_acceptance_above_appetite(client, unit, user_factory):
    from governance.services.risks import approve_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)

    with pytest.raises(ValidationError, match="other than the owner"):
        approve_risk_acceptance(risk, owner)
    client.force_login(owner)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert "Waiting for a risk manager other than the owner" in page
    assert reverse("management:risk-acceptance-approve", args=[risk.pk]) not in page


@pytest.mark.django_db
def test_changing_the_accepted_residual_reopens_the_second_line_decision(unit, user_factory):
    from governance.services.risks import approve_risk_acceptance, assess_risk

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    approve_risk_acceptance(risk, manager)

    assess_risk(risk, owner, rationale="New threat data.", residual_probability=4, residual_impact=2)
    risk.refresh_from_db()
    assert risk.acceptance_approved_by is None
    with pytest.raises(ValidationError, match="needs another risk manager.s approval"):
        assess_risk(risk, owner, rationale="Monitor it.", status=RiskStatus.MONITORING)


@pytest.mark.django_db
def test_whoever_recorded_the_acceptance_cannot_approve_it_after_handing_the_risk_over(
    client, unit, user_factory
):
    from governance.services.risks import approve_risk_acceptance

    accepter = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    successor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, accepter)
    # Handing the risk over records no assessment: the acceptance is still the accepter's.
    GovernanceRisk.objects.filter(pk=risk.pk).update(owner=successor)
    risk.refresh_from_db()

    with pytest.raises(ValidationError, match="whoever recorded it"):
        approve_risk_acceptance(risk, accepter)
    client.force_login(accepter)
    page = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert page.context["can_decide_acceptance"] is False
    assert reverse("management:risk-acceptance-approve", args=[risk.pk]) not in page.text


@pytest.mark.django_db
def test_accepting_above_appetite_while_in_monitoring_keeps_the_risk_open_until_approved(unit, user_factory):
    from governance.services.risks import approve_risk_acceptance, assess_risk

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, residual_probability=3, residual_impact=3)
    GovernanceRisk.objects.filter(pk=risk.pk).update(status=RiskStatus.MONITORING)
    record_risk_snapshot(GovernanceRisk.objects.get(pk=risk.pk), owner, rationale="Treated; monitoring.")
    acceptance = {
        "response": RiskResponse.ACCEPT,
        "rationale": "Treating further costs more.",
        "accepted_until": timezone.localdate() + timedelta(days=90),
    }

    with pytest.raises(ValidationError, match="keep it open until approved"):
        assess_risk(risk, owner, **acceptance)
    risk.refresh_from_db()
    assert (risk.response, risk.status) == (RiskResponse.MITIGATE, RiskStatus.MONITORING)
    assess_risk(risk, owner, status=RiskStatus.OPEN, **acceptance)
    approve_risk_acceptance(risk, manager)
    assert (
        assess_risk(risk, owner, status=RiskStatus.MONITORING, rationale="Approved.").status == "MONITORING"
    )


@pytest.mark.django_db
def test_a_new_acceptance_term_clears_the_approval(unit, user_factory):
    from governance.services.risks import approve_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    approve_risk_acceptance(risk, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    risk.refresh_from_db()

    record_risk_snapshot(
        risk, owner, rationale="Extended.", accepted_until=timezone.localdate() + timedelta(days=120)
    )
    risk.refresh_from_db()
    assert risk.acceptance_approved_at is None


@pytest.mark.django_db
def test_an_api_residual_change_clears_the_approval(client, unit, user_factory):
    from governance.services.risks import approve_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    approve_risk_acceptance(risk, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))

    client.force_login(owner)
    response = client.patch(
        f"/api/v1/management/risks/{risk.pk}/",
        {"residual_probability": 4, "residual_impact": 2, "rationale": "New threat data."},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    risk.refresh_from_db()
    assert risk.acceptance_approved_at is None


@pytest.mark.django_db
def test_acceptances_awaiting_approval_are_listed_for_who_may_approve_them(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    waiting = _accepted_above_appetite(unit, owner)
    # Below the appetite an acceptance needs no second line.
    create_risk(
        unit, owner, code="R-LOW", response=RiskResponse.ACCEPT, residual_probability=2, residual_impact=2
    )
    focus = reverse("management:risk-list") + "?focus=acceptance_pending"

    def listed():
        return {risk.pk for risk in client.get(focus).context["page"]}

    client.force_login(manager)
    assert listed() == {waiting.pk}
    # The Tasks page and the overview lead there, whatever the closed task pool.
    assert f'href="{focus}' in client.get(reverse("management:task-list")).text
    priorities = client.get(reverse("management:grc-overview")).context["priorities"]
    assert priorities[0]["url"].startswith(focus)
    client.force_login(owner)
    assert listed() == set()


@pytest.mark.django_db
def test_an_acceptance_without_a_recorded_acceptance_assessment_is_still_listed(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    # Accepted above appetite with no ACCEPTANCE assessment (e.g. recorded before the snapshots).
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=3, residual_impact=3)
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))

    page = client.get(reverse("management:risk-list"), {"focus": "acceptance_pending"}).context["page"]
    assert {item.pk for item in page} == {risk.pk}


@pytest.mark.django_db
def test_decision_counts_match_their_list_whatever_unit_is_selected(client, unit, other_unit, user_factory):
    import html
    import re

    from tests.support.management_dashboard import _select_unit

    for risk_unit in (unit, other_unit):
        _accepted_above_appetite(risk_unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=risk_unit))
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=None))
    _select_unit(client, unit)

    tasks = client.get(reverse("management:task-list")).text
    url, count = re.search(
        r'href="([^"]*focus=acceptance_pending[^"]*)">Risk acceptances to approve \((\d+)\)', tasks
    ).groups()
    assert int(count) == 2
    assert client.get(html.unescape(url)).context["page"].paginator.count == 2


@pytest.mark.django_db
def test_second_line_returns_an_acceptance_above_appetite_with_a_reason(client, unit, user_factory):
    from core.models import Notification
    from governance.services.risks import acceptance_awaits_decision, return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    url = reverse("management:risk-acceptance-return", args=[risk.pk])
    client.force_login(manager)

    client.post(url, {"reason": " "})
    assert not AuditEvent.objects.filter(action="WORKFLOW_RISK_ACCEPTANCE_RETURNED").exists()
    assert client.post(url, {"reason": "Treat it: the control is cheap."}).status_code == 302
    event = AuditEvent.objects.get(action="WORKFLOW_RISK_ACCEPTANCE_RETURNED", object_id=str(risk.pk))
    assert (event.actor, event.metadata["reason"]) == (manager, "Treat it: the control is cheap.")
    assert Notification.objects.filter(
        recipient=owner, dedup_key__startswith="risk-acceptance-returned:"
    ).exists()
    risk.refresh_from_db()
    assert acceptance_awaits_decision(risk)
    with pytest.raises(ValidationError, match="other than the owner"):
        return_risk_acceptance(risk, owner, reason="Self-return.")

    client.force_login(owner)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert "Treat it: the control is cheap." in page
    # A new acceptance answers the return: its reason no longer shows.
    record_risk_snapshot(
        risk, owner, rationale="Kept.", accepted_until=timezone.localdate() + timedelta(days=60)
    )
    assert (
        "Treat it: the control is cheap."
        not in client.get(reverse("management:risk-detail", args=[risk.pk])).text
    )


@pytest.mark.django_db
def test_a_returned_acceptance_is_listed_as_action_required_until_it_is_read(client, unit, user_factory):
    from django.utils import timezone

    from core.models import Notification, NotificationSeverity
    from core.review import notify
    from governance.services.risks import return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    return_risk_acceptance(
        risk, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), reason="Treat it instead."
    )
    returned = Notification.objects.get(recipient=owner, dedup_key__startswith="risk-acceptance-returned:")
    # A warning without a record to act on is only a warning.
    plain = notify(owner, key="plain", title="Plain", message="m", link="", severity="WARNING")
    client.force_login(owner)

    def listed(severity):
        return {
            item.pk
            for item in client.get(reverse("management:notification-list"), {"severity": severity}).context[
                "page"
            ]
        }

    assert returned.severity == NotificationSeverity.WARNING
    assert returned.pk in listed("ACTION") and plain.pk not in listed("ACTION")
    assert {returned.pk, plain.pk} <= listed("WARNING")
    # Once the owner has answered or read it, the request is gone.
    Notification.objects.filter(pk=returned.pk).update(read_at=timezone.now())
    assert returned.pk not in listed("ACTION")


@pytest.mark.django_db
def test_a_returned_acceptance_is_neither_approved_nor_returned_again_until_the_owner_answers(
    unit, user_factory
):
    from core.models import Notification
    from governance.services.risks import approve_risk_acceptance, return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    return_risk_acceptance(risk, first, reason="Treat it instead.")

    returned = Notification.objects.filter(recipient=owner, dedup_key__startswith="risk-acceptance-returned:")
    with pytest.raises(ValidationError, match="already returned to the owner"):
        approve_risk_acceptance(risk, second)
    with pytest.raises(ValidationError, match="already returned to the owner"):
        return_risk_acceptance(risk, second, reason="Again.")
    risk.refresh_from_db()
    assert risk.acceptance_approved_at is None and returned.count() == 1

    # The owner's new acceptance puts it back before the deciders.
    record_risk_snapshot(
        risk, owner, rationale="Shorter.", accepted_until=timezone.localdate() + timedelta(days=30)
    )
    assert approve_risk_acceptance(risk, second).acceptance_approved_at is not None


@pytest.mark.django_db
def test_resubmitted_acceptance_tells_the_deciders_it_follows_a_return(unit, user_factory):
    from core.localization import format_date
    from core.models import Notification
    from governance.services.risks import return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    notices = Notification.objects.filter(recipient=manager, dedup_key__startswith="risk-acceptance:")
    (first,) = notices
    assert not first.message.startswith("Acceptance resubmitted")
    return_risk_acceptance(risk, manager, reason="Treat it instead.")
    until = timezone.localdate() + timedelta(days=60)

    record_risk_snapshot(risk, owner, rationale="Kept.", accepted_until=until)

    resubmitted = notices.get(read_at=None)
    assert resubmitted.message == (f"Acceptance resubmitted after return: valid until {format_date(until)}.")


@pytest.mark.django_db
def test_daily_review_opens_the_acceptance_task_of_legacy_risks_and_closes_cleared_ones(unit, user_factory):
    from core.models import Notification
    from governance.services.risks import schedule_risk_reviews
    from work.models import Task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    policy = RiskPolicy.objects.filter(pk=RiskPolicy.current().pk)
    # Accepted within the appetite of its day (residual Medium): as before the rule, no task, no notice.
    policy.update(appetite_level="MEDIUM")
    risk = _accepted_above_appetite(unit, owner)
    key = f"governance.governancerisk:{risk.pk}:grc-pending"
    assert not Task.objects.filter(source_key=key).exists()
    policy.update(appetite_level="LOW")
    notices = Notification.objects.filter(recipient=manager, dedup_key__startswith="risk-acceptance:")

    schedule_risk_reviews()
    schedule_risk_reviews()
    task = Task.objects.get(source_key=key)
    assert not task.is_terminal and notices.count() == 1

    # Raising the appetite to the residual clears the decision: the task no longer strands.
    policy.update(appetite_level="MEDIUM")
    schedule_risk_reviews()
    task.refresh_from_db()
    assert task.status == "CANCELLED"


@pytest.mark.django_db
def test_daily_review_takes_no_task_graph_lock_when_no_acceptance_task_changes(
    unit, user_factory, monkeypatch
):
    from governance.services.risks import schedule_risk_reviews
    from work import project_services

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _accepted_above_appetite(unit, owner)  # Its task is already open.
    # Within appetite: no task.
    create_risk(unit, owner, code="R-LOW", response=RiskResponse.ACCEPT, residual_impact=2)
    locks = []
    # The graph lock is global until commit: an unchanged daily run must not take it.
    monkeypatch.setattr(project_services, "lock_graph", lambda: locks.append(True))

    schedule_risk_reviews()
    assert locks == []


@pytest.mark.django_db
def test_current_policy_box_lays_out_its_figures_and_shows_the_escalation_level(client, user_factory):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=None))
    page = client.get(reverse("management:risk-policy-list")).text
    start = page.rindex("<section", 0, page.index("Existing policy"))
    box = page[start : page.index("</section>", start)]
    assert "Escalation level" in box
    assert f"<dd>{RiskPolicy.current().get_escalation_level_display()}</dd>" in box
    # As a shrink-to-fit flex item the figure grid collapsed to a one-character column.
    assert "justify-between" not in box


@pytest.mark.django_db
def test_new_policy_draft_asks_the_other_governance_managers_to_approve_it(client, user_factory, unit):
    from core.models import Notification

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)  # Cannot approve: not global.
    current = RiskPolicy.current()
    today = timezone.localdate()
    fields = ("appetite_level", "capacity_level", "escalation_level", "review_interval_months")
    client.force_login(author)
    response = client.post(
        reverse("management:risk-policy-create"),
        {
            **{field: getattr(current, field) for field in fields},
            **matrix_payload(current),
            "semver": "9.0.0",
            "effective_from": today.isoformat(),
            "next_review": (today + timedelta(days=365)).isoformat(),
            "notes": "Raise the escalation threshold.",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    draft = RiskPolicy.objects.get(semver="9.0.0")
    notices = Notification.objects.filter(dedup_key__startswith=f"risk-policy-draft:{draft.pk}:")
    assert [notice.recipient for notice in notices] == [approver]
    assert notices.get().title == f"Risk policy {draft.version} awaits your approval"
    assert not {author, unit_manager} & {notice.recipient for notice in notices}
    # Whoever rewrites the draft becomes one of its authors and cannot approve it either.
    client.force_login(approver)
    response = client.post(
        reverse("management:risk-policy-edit", args=[draft.pk]),
        {
            **{field: getattr(current, field) for field in fields},
            **matrix_payload(current),
            "semver": "9.0.0",
            "effective_from": today.isoformat(),
            "next_review": (today + timedelta(days=365)).isoformat(),
            "notes": "Rewritten by another manager.",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    with pytest.raises(ValidationError, match="other than its authors"):
        approve_risk_policy(draft, approver)
    page = client.get(reverse("management:risk-policy-list")).text
    assert reverse("management:risk-policy-approve", args=[draft.pk]) not in page
    approve_risk_policy(draft, user_factory(role=Role.GOVERNANCE_MANAGER, unit=None))


@pytest.mark.django_db
def test_status_only_change_asks_to_justify_the_status_and_reads_as_such(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner, rationale="Initial analysis.")
    url = reverse("management:risk-edit", args=[risk.pk])
    client.force_login(owner)

    refused = client.post(url, risk_payload(risk, status=RiskStatus.MONITORING))
    assert refused.context["form"].errors["rationale"] == ["Justify the status change."]
    saved = client.post(url, risk_payload(risk, status=RiskStatus.MONITORING, rationale="Under watch."))
    assert saved.status_code == 302, saved.context["form"].errors
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert "Treatment · In monitoring" in page
    # A new residual is a reassessment, even when the status moves with it.
    risk.refresh_from_db()
    saved = client.post(
        url,
        risk_payload(
            risk, status=RiskStatus.OPEN, residual_probability=1, residual_impact=1, rationale="New data."
        ),
    )
    assert saved.status_code == 302, saved.context["form"].errors
    assert risk.assessments.first().decision == RiskAssessmentDecision.REASSESSMENT


@pytest.mark.django_db
def test_risk_list_lists_closed_risks_last_and_names_its_focus_apart_from_the_status(
    client, unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    closed = create_risk(unit, owner, code="R-A", status=RiskStatus.CLOSED)
    open_risk = create_risk(unit, owner, code="R-B")
    client.force_login(owner)

    response = client.get(reverse("management:risk-list"))

    assert list(response.context["page"].object_list) == [open_risk, closed]
    focus = next(control for control in response.context["filter_controls"] if control["name"] == "focus")
    labels = dict((str(value), str(label)) for value, label in focus["choices"])
    assert labels["open"] == "Not closed" and labels["critical"] == "Critical, not closed"
    # The active filter summary says the same.
    summary = client.get(reverse("management:risk-list"), {"focus": "overdue"}).context["active_filter"]
    assert summary == "risks not closed with an overdue review"


@pytest.mark.locale("en")
@pytest.mark.django_db
def test_risk_form_shows_the_score_rules_and_policy_before_saving(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    policy = RiskPolicy.current()
    client.force_login(owner)

    html = client.get(reverse("management:risk-create")).text

    assert "js/risk-score.js" in html
    assert "<output" in html and "data-risk-score" in html
    for name, value in {
        "appetite": policy.appetite_level,
        "capacity": policy.capacity_level,
        "escalation": policy.escalation_level,
    }.items():
        assert f'data-{name}="{value}"' in html
    assert "data-matrix=" in html
    assert 'data-label-critical="Critical"' in html
    # The same rules next to the assessment and next to the response.
    assert len(re.findall("Above appetite: accepting needs another risk manager.s approval", html)) >= 2
    assert html.count("At or above the escalation level: an external decision is required") >= 1
    assert "Above capacity, beyond the category tolerance or at the escalation level" in html
    assert "Required when changing status or reassessing." in html


@pytest.mark.locale("en")
@pytest.mark.django_db
def test_risk_next_action_edit_link_opens_the_status_field(unit, user_factory):
    from governance.services.risks import risk_next_action

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.MITIGATE, status=RiskStatus.OPEN)
    action = risk_next_action(risk, can_act=True)
    edit = [issue for issue in action["pending"] if str(issue) == "Edit the risk"]
    assert edit and edit[0].url == reverse("management:risk-edit", args=[risk.pk]) + "#id_status"
