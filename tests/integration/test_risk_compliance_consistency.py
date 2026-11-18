"""Finding-side changes and risk-side state stay consistent across the two modules."""

from datetime import timedelta

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, Role
from governance.models import GovernanceRisk, RiskInstitutionalOrigin
from governance.services import institutional_risks as risks
from governance.services.risks import record_risk_snapshot, risk_review_context
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.institutional_grc import failed_assessment, pdf_upload
from tests.support.institutional_grc import grc_case as _fixture_grc_case
from tests.support.risk_governance import create_risk

grc_case = _fixture_grc_case
catalog_factory = compliance_cases.catalog_factory

pytestmark = pytest.mark.django_db


def _action(finding, owner, title="Correct", due=0, actor=None):
    from compliance.services.findings import create_finding_action

    return create_finding_action(
        finding=finding,
        actor=actor or owner,
        title=title,
        description="d",
        owner=owner,
        due_date=timezone.localdate() + timedelta(days=due),
    )


def test_editing_a_shared_action_keeps_the_decision_but_adding_one_reopens_it(grc_case, user_factory):
    from compliance.services.findings import edit_finding_action

    owner, reviewer, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    first = _action(finding, owner)
    GovernanceRisk.objects.filter(pk=risk.pk).update(external_decision_required=True)
    risk.refresh_from_db()
    today = timezone.localdate()
    referral = risks.send_treatment(risk, owner, authority="Board", reference="X", expected_on=today)
    risks.return_treatment(
        referral,
        user_factory(role=Role.GOVERNANCE_MANAGER),
        outcome="APPROVED",
        decided_on=today,
        document=pdf_upload(),
        notes="ok",
    )
    edit_finding_action(
        first, owner, title="Correct now", description="d", owner=owner, due_date=today + timedelta(days=5)
    )
    assert not risks.treatment_issues(risk)

    added = _action(finding, owner, title="Second correction", actor=reviewer)
    assert risks.treatment_issues(risk)
    assert (
        Notification.objects.filter(
            recipient=risk.owner,
            dedup_key__startswith=f"governance:risk:{risk.pk}:shared-action:",
            dedup_key__endswith=":linked",
        ).count()
        == 1
    )
    assert added.risk_treatment_links.filter(risk=risk).exists()


def test_removing_a_risk_from_the_finding_undoes_its_derived_links(grc_case):
    from compliance.services.findings import set_finding_risks

    owner, _, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    action = _action(finding, owner)
    other = create_risk(risk.unit, owner, code="R-02")
    assert RiskInstitutionalOrigin.objects.filter(risk=risk, finding=finding).exists()

    set_finding_risks(finding, owner, [other])

    assert not risk.treatment_actions.exists()
    assert other.treatment_actions.filter(finding_action=action).exists()
    assert not RiskInstitutionalOrigin.objects.filter(risk=risk, finding=finding).exists()
    # Not a deliberate exclusion: linking the risk again shares the action again.
    set_finding_risks(finding, owner, [other, risk])
    assert risk.treatment_actions.filter(finding_action=action).exists()


@pytest.mark.parametrize("remove_from_finding", [False, True])
def test_unlinking_a_reviewed_corrective_action_keeps_its_history(grc_case, client, remove_from_finding):
    from compliance.services.findings import set_finding_risks

    owner, _, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    corrective = _action(finding, owner, due=-1)
    link = risk.treatment_actions.get(finding_action=corrective)
    review = risks.review_treatment_action(
        link, owner, period_end=timezone.localdate(), outcome="NOT_DELIVERED", evidence=pdf_upload()
    )

    if remove_from_finding:
        other = create_risk(risk.unit, owner, code="R-02")
        set_finding_risks(finding, owner, [other])
        assert other.treatment_actions.active().filter(finding_action=corrective).exists()
    else:
        risks.cancel_treatment_task(risk, owner, action=link, reason="Replaced.")
        risks.sync_finding_treatments(finding, owner)

    link.refresh_from_db()
    assert link.detached_at and link.reviews.get() == review
    assert not risk.treatment_actions.active().exists()
    assert "shared_actions" not in risks.treatment_payload(risk)
    GovernanceRisk.objects.filter(pk=risk.pk).update(status="TREATING")
    risk.refresh_from_db()
    assert not risk.treatment_overdue
    client.force_login(owner)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert page.status_code == 200
    assert "Removed treatment actions" in page.text
    assert reverse("management:risk-action-review-evidence", args=[review.pk]) in page.text

    if remove_from_finding:
        set_finding_risks(finding, owner, [other, risk])
    else:
        risks.link_finding_treatment(risk, owner, finding_action=corrective)
    restored = risk.treatment_actions.active().get(finding_action=corrective)
    assert restored.pk != link.pk and not restored.reviews.exists()
    assert link.reviews.get() == review


@pytest.mark.django_db(transaction=True)
def test_manual_corrective_action_link_starts_its_own_transaction(grc_case, client):
    owner, _, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    corrective = _action(finding, owner)
    link = risk.treatment_actions.get(finding_action=corrective)
    risks.cancel_treatment_task(risk, owner, action=link, reason="Replace link with treatment plan details.")
    assert not connection.in_atomic_block
    client.force_login(owner)
    response = client.post(
        reverse("management:risk-treatment", args=[risk.pk]),
        {"action": "share", "finding_action": str(corrective.pk), "approach": "Verify the outcome."},
    )
    assert response.status_code == 302
    restored = risk.treatment_actions.active().get(finding_action=corrective)
    assert restored.approach == "Verify the outcome."


def test_a_late_shared_action_makes_the_treatment_overdue(grc_case, client):
    from django.urls import reverse

    owner, _, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    action = _action(finding, owner, due=1)
    GovernanceRisk.objects.filter(pk=risk.pk).update(status="TREATING", due_date=None)
    risk.refresh_from_db()
    assert not risk.treatment_overdue
    type(action).objects.filter(pk=action.pk).update(due_date=timezone.localdate() - timedelta(days=1))
    assert risk.treatment_overdue
    client.force_login(owner)
    listing = client.get(reverse("management:risk-list"), {"focus": "treatment_overdue"})
    assert risk.code in listing.text


def test_only_the_owner_reassessment_considers_control_results(grc_case, user_factory):
    owner, _, _, _, risk = grc_case
    failed_assessment(grc_case)
    assert risk_review_context(risk)["pending"]

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    record_risk_snapshot(risk, manager, rationale="Typo fixed")
    assert risk_review_context(risk)["pending"]

    record_risk_snapshot(risk, owner, rationale="Results considered")
    assert not risk_review_context(risk)["pending"]
    # The scheduler and any reader compare the same set, whoever asks.
    assert not risk_review_context(risk, manager)["pending"]
