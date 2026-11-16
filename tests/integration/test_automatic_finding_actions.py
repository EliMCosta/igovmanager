import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceFinding, FindingAction
from compliance.services.findings import create_finding_action, set_finding_risks
from core.models import Role
from governance.services.institutional_risks import cancel_treatment_task, sync_finding_treatments
from tests.support import compliance as cases
from tests.support.compliance_campaigns import running_campaign
from tests.support.risk_governance import create_risk

catalog_factory = cases.catalog_factory
pytestmark = pytest.mark.django_db


@pytest.fixture
def case(catalog_factory, user_factory, unit):
    owner, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=assessment, title="Gap", owner=owner
    )
    risk = create_risk(unit, owner)
    return owner, finding, risk


def action_for(owner, finding):
    return create_finding_action(
        finding=finding,
        actor=owner,
        title="Correct access",
        description="Remove access",
        owner=owner,
        due_date=timezone.localdate(),
    )


def test_new_action_is_shared_and_visible(client, case):
    owner, finding, risk = case
    set_finding_risks(finding, owner, [risk])
    action = action_for(owner, finding)
    link = risk.treatment_actions.get()
    assert link.finding_action == action and link.task_id is None
    assert link.assignee == action.owner and link.due_date == action.due_date
    client.force_login(owner)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert page.status_code == 200 and "Correct access" in page.text
    assert 'id="treatment-share-action"' not in page.text
    assert sync_finding_treatments(finding, owner) == 0
    assert risk.treatment_actions.count() == 1


def test_linking_existing_actions_to_multiple_risks(case):
    owner, finding, risk = case
    action = action_for(owner, finding)
    second = create_risk(risk.unit, owner, code="R-02")
    set_finding_risks(finding, owner, [risk, second])
    assert action.risk_treatment_links.count() == 2
    set_finding_risks(finding, owner, [risk, second])
    assert action.risk_treatment_links.count() == 2
    assert FindingAction.objects.filter(finding=finding).count() == 1


def test_explicit_exclusion_is_not_recreated(case):
    owner, finding, risk = case
    set_finding_risks(finding, owner, [risk])
    action = action_for(owner, finding)
    cancel_treatment_task(
        risk, owner, action=risk.treatment_actions.get(), reason="Does not mitigate this risk"
    )
    assert sync_finding_treatments(finding, owner) == 0
    assert not action.risk_treatment_links.exists()


def test_completed_included_cancelled_and_closed_excluded(case):
    owner, finding, risk = case
    first = action_for(owner, finding)
    second = action_for(owner, finding)
    FindingAction.objects.filter(pk=first.pk).update(status="COMPLETED")
    FindingAction.objects.filter(pk=second.pk).update(status="CANCELLED")
    set_finding_risks(finding, owner, [risk])
    assert list(risk.treatment_actions.values_list("finding_action_id", flat=True)) == [first.pk]
    risk.status = "CLOSED"
    risk.save()
    third = action_for(owner, finding)
    assert not third.risk_treatment_links.exists()


def test_unauthorized_link_does_not_share(case, user_factory):
    owner, finding, risk = case
    action = action_for(owner, finding)
    outsider = user_factory(role=Role.AUDITOR)
    from django.core.exceptions import ValidationError

    with pytest.raises(ValidationError):
        set_finding_risks(finding, outsider, [risk])
    assert not action.risk_treatment_links.exists()


def test_backfill_is_audited_and_idempotent(case):
    from django.core.management import call_command

    from core.models import AuditEvent

    owner, finding, risk = case
    action = action_for(owner, finding)
    finding.risks.add(risk)  # Legacy association created before automatic linking.
    call_command("sync_finding_risk_actions", actor=owner.username)
    assert not action.risk_treatment_links.exists()
    call_command("sync_finding_risk_actions", actor=owner.username, apply=True)
    call_command("sync_finding_risk_actions", actor=owner.username, apply=True)
    assert action.risk_treatment_links.count() == 1
    assert (
        AuditEvent.objects.filter(
            action="WORKFLOW_TREATMENT_FINDING_ACTION_LINKED",
            object_id=str(risk.pk),
            metadata__automatic=True,
        ).count()
        == 1
    )
