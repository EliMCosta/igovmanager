from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role, UserIdentity
from governance import models as m
from governance.services import pdca
from governance.services.risk_planning import coverage
from governance.templatetags.govtic import planning_relations
from tests.support import planning_workspace as cases
from tests.support.pdca import approve
from tests.support.risk_governance import create_risk, risk_payload

planning_case = cases.planning_case
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "language,fragment", [("en", "this risk"), ("pt-br", "este risco"), ("es", "este riesgo")]
)
def test_new_risk_rejection_preserves_form_and_does_not_write(client, unit, user_factory, language, fragment):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    UserIdentity.objects.filter(user=manager).update(preferred_language=language)
    client.force_login(manager)
    data = risk_payload(unit=unit.pk, owner=manager.pk, status="TREATING", code="GUIDANCE-NEW")
    with override(language):
        response = client.post(reverse("management:risk-create"), data)
    assert response.status_code == 200
    assert fragment in response.context["form"].non_field_errors()[0]
    assert response.context["form"]["status"].value() == "TREATING"
    assert response.context["form"]["description"].value() == data["description"]
    assert response.context["risk_planning"]["new"]
    assert not m.GovernanceRisk.objects.filter(code="GUIDANCE-NEW").exists()


@pytest.mark.parametrize("relation", ["direct", "planned", "update"])
def test_summary_uses_all_gate_relationships(planning_case, relation):
    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    planned = action.plan_risks.get()
    if relation == "direct":
        action.governance_risks.add(risk)
    elif relation == "planned":
        planned.linked_risk = risk
        planned.save()
    else:
        assert coverage(risk, manager)["state"] == "UNLINKED"
        approve(revision, manager, approver)
        period = revision.monitoring_periods.first()
        m.PlanningRiskUpdate.objects.create(
            risk=planned,
            linked_risk=risk,
            updated_by=manager,
            period=period,
            status="OPEN",
            probability=2,
            impact=2,
            narrative="New risk linked during monitoring.",
        )
    if relation != "update":
        assert coverage(risk, manager)["state"] == "UNAUTHORIZED"
        with pytest.raises(ValidationError):
            pdca.require_risk(risk)
        approve(revision, manager, approver)
    assert coverage(risk, manager)["state"] == "AUTHORIZED"
    assert pdca.require_risk(risk).pk == action.pk
    assert not coverage(risk, manager)["rows"][0]["edit_url"]


def risk_only_reader(user_factory, unit):
    role = AccessRole.objects.create(code="RISK_ONLY_GUIDANCE", name="Risk only")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE))
    )
    return user_factory(role=role, unit=unit)


def test_hidden_action_and_error_do_not_expose_planning_details(planning_case, client, user_factory):
    manager, _, cycle, _, need, _, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    action.visibility = "RESTRICTED"
    action.save()
    result = coverage(risk, reader)
    assert result["state"] == "UNAUTHORIZED"
    assert result["rows"] == []
    assert not result["can_refer"]
    client.force_login(reader)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk, status="TREATING")
    )
    assert response.status_code == 200
    assert action.code not in str(response.context["form"].errors)
    risk.refresh_from_db()
    assert risk.status == "OPEN"
    assert not risk.assessments.exists()


def test_window_and_urgency_remain_required_and_actionable(planning_case):
    manager, _, _, _, need, _, action = planning_case
    risk = create_risk(need.unit, manager)
    action.governance_risks.add(risk)
    row = coverage(risk, manager)["rows"][0]
    assert "urgent authorization" in row["reason"]
    assert row["resolution_url"] == reverse("management:planning-pdca", args=[action.plan_revision_id])
    action.planned_start = timezone.localdate() + timedelta(days=2)
    action.save()
    row = coverage(risk, manager)["rows"][0]
    assert "outside" in row["reason"]
    assert row["resolution_url"] == row["edit_url"]


def test_restricted_annex_hides_its_action_in_both_risk_panels(planning_case, user_factory):
    *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    assert coverage(risk, reader)["rows"] and planning_relations(risk, reader)
    annex = m.PlanningAnnex.objects.create(
        plan_revision=revision, title="Restricted annex", purpose="Restricted detail", visibility="RESTRICTED"
    )
    m.PlanningAction.objects.filter(pk=action.pk).update(annex=annex)
    assert coverage(risk, reader)["rows"] == []
    assert planning_relations(risk, reader) == []
