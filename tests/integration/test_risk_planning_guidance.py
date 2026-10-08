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
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as cases
from tests.support.pdca import approve
from tests.support.risk_governance import create_risk, risk_payload

planning_case = cases.planning_case
catalog_factory = compliance_cases.catalog_factory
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
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(risk, status="TREATING", rationale="Treatment starts."),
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


def _urls(paths):
    return [path.url for path in paths if path.url]


def test_planning_paths_offer_editable_revision_within_scope(planning_case, user_factory):
    from core.forms import person_label
    from governance.services.risk_planning import planning_paths

    manager, _, cycle, _, need, revision, _ = planning_case
    risk = create_risk(need.unit, manager)
    urls = _urls(planning_paths(manager, risk=risk))
    action_url = reverse("management:planning-content-create", args=["action", revision.pk])
    risk_url = reverse("management:planning-content-create", args=["risk", revision.pk])
    assert f"{action_url}?governance_risks={risk.pk}" in urls
    assert f"{risk_url}?linked_risk={risk.pk}" in urls
    # Someone who cannot edit the plan gets no link, only whom to ask.
    reader_paths = planning_paths(risk_only_reader(user_factory, need.unit), risk=risk)
    assert not _urls(reader_paths)
    assert person_label(manager) in reader_paths[-1]
    # A cycle that does not cover the risk's unit offers nothing.
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    assert not _urls(planning_paths(manager, risk=risk))


def test_planning_paths_offer_open_period_and_registered_demand(planning_case, client):
    from governance.services.planning_value import refer_source
    from governance.services.risk_planning import planning_paths

    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    planned = action.plan_risks.get()
    urls = _urls(planning_paths(manager, risk=risk))
    update_url = next(url for url in urls if "/monitoring/" in url)
    assert update_url.startswith(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"])
    )
    assert f"target={planned.pk}" in update_url and f"linked_risk={risk.pk}" in update_url
    client.force_login(manager)
    assert client.get(update_url).context["form"]["linked_risk"].value() == str(risk.pk)
    demand = refer_source(manager, "risk", risk.pk)
    demand_url = reverse("management:planning-value-detail", args=["needs", demand.pk])
    assert demand_url in _urls(planning_paths(manager, risk=risk))


def test_planning_content_prefill_keeps_only_visible_choices(planning_case, client):
    import uuid

    manager, _, _, _, need, revision, _ = planning_case
    risk = create_risk(need.unit, manager)
    client.force_login(manager)
    url = reverse("management:planning-content-create", args=["risk", revision.pk])
    assert client.get(url, {"linked_risk": risk.pk}).context["form"]["linked_risk"].value() == str(risk.pk)
    assert client.get(url, {"linked_risk": uuid.uuid4()}).context["form"]["linked_risk"].value() is None
    assert client.get(url, {"linked_risk": "not-a-uuid"}).status_code == 200
    action_url = reverse("management:planning-content-create", args=["action", revision.pk])
    form = client.get(action_url, {"governance_risks": risk.pk}).context["form"]
    assert [str(pk) for pk in form["governance_risks"].value()] == [str(risk.pk)]


def test_unlinked_risk_detail_links_to_a_planning_path(planning_case, client):
    manager, *_, need, revision, _ = planning_case
    risk = create_risk(need.unit, manager)
    client.force_login(manager)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    path = response.context["risk_planning"]["paths"][0]
    assert path.url.startswith(reverse("management:planning-content-create", args=["action", revision.pk]))
    assert path.url.replace("&", "&amp;").encode() in response.content
    assert response.context["next_action"]["pending"][0].url == path.url


@pytest.mark.locale("en")
def test_accepted_risk_shows_no_planning_gate(planning_case, client):
    manager, *_, need, _, _ = planning_case
    risk = create_risk(need.unit, manager, response="ACCEPT")
    client.force_login(manager)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert b"needs no planning link" in response.content
    assert b"No planning link" not in response.content
    assert not response.context["risk_planning"]["paths"]


def test_risk_edit_names_the_specific_coverage_failure(planning_case, client):
    manager, *_, need, _, action = planning_case
    risk = create_risk(need.unit, manager)
    action.governance_risks.add(risk)
    client.force_login(manager)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(risk, status="TREATING", rationale="Treatment starts."),
    )
    assert response.status_code == 200
    errors = response.context["form"].non_field_errors()
    assert [str(row["reason"]) for row in response.context["risk_planning"]["rows"]] == list(errors)
    assert action.code in errors[0]


def test_monitoring_update_link_is_shown_as_provisional(planning_case):
    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    approve(revision, manager, approver)
    m.PlanningRiskUpdate.objects.create(
        risk=action.plan_risks.get(),
        linked_risk=risk,
        updated_by=manager,
        period=revision.monitoring_periods.order_by("period_start").first(),
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Linked during monitoring.",
    )
    with override("en"):
        (provenance,) = coverage(risk, manager)["rows"][0]["provenance"]
    assert "monitoring update" in provenance and "provisional" in provenance


def test_baseline_detail_links_to_a_commitment_path(planning_case, catalog_factory, client):
    from compliance.models import ComplianceProgram
    from tests.support.compliance import configured_baseline

    manager, *_, revision, _ = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="PATHS", name="Paths program")
    baseline, _ = configured_baseline(program, release, control, manager)
    client.force_login(manager)
    response = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    url = reverse("management:planning-content-create", args=["commitment", revision.pk])
    url += f"?baseline={baseline.pk}"
    assert url in _urls(response.context["planning_paths"])
    assert url.encode() in response.content
    (planning,) = [item for item in response.context["readiness"] if item["key"] == "planning"]
    assert planning["url"] == url
    assert client.get(url).context["form"]["baseline"].value() == str(baseline.pk)


def _many_plan_risks(planning_case, user_factory, count=12):
    """Plan risks with several owners, approved, with every monitoring period started and open."""
    manager, approver, _, _, need, revision, action = planning_case
    template = action.plan_risks.get()
    values = {
        field.attname: getattr(template, field.attname)
        for field in m.PlanningRisk._meta.concrete_fields
        if not field.primary_key
    }
    owners = [user_factory(unit=need.unit) for _ in range(3)]
    clones = [
        m.PlanningRisk(**{**values, "code": f"PR-{index:02}", "owner_id": owners[index % 3].pk})
        for index in range(count)
    ]
    m.PlanningRisk.objects.bulk_create(clones)
    approve(revision, manager, approver)
    for offset, period in enumerate(revision.monitoring_periods.order_by("period_start")):
        m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
            period_start=timezone.localdate() - timedelta(days=offset)
        )
    return create_risk(need.unit, manager)


def test_planning_paths_stay_cheap_for_who_cannot_update(
    planning_case, user_factory, django_assert_max_num_queries
):
    from governance.services.risk_planning import planning_paths

    risk = _many_plan_risks(planning_case, user_factory)
    reader = user_factory(role=Role.VIEWER, unit=risk.unit)
    with django_assert_max_num_queries(40):
        paths = planning_paths(reader, risk=risk)
    assert not _urls(paths)


def test_planning_paths_link_to_planning_beyond_the_limit(planning_case, user_factory):
    from governance.services.risk_planning import PATH_LIMIT, planning_paths

    risk = _many_plan_risks(planning_case, user_factory)
    urls = _urls(planning_paths(planning_case[0], risk=risk))
    assert urls[-1] == reverse("management:planning-list")
    assert len(urls) == PATH_LIMIT + 1


def test_planning_paths_offer_only_the_latest_open_period(planning_case, user_factory):
    from governance.services.risk_planning import planning_paths

    risk = _many_plan_risks(planning_case, user_factory, count=2)
    revision = planning_case[5]
    latest = revision.monitoring_periods.order_by("-period_start").first()
    urls = _urls(planning_paths(planning_case[0], risk=risk))
    assert len(urls) == 3
    assert all(f"/monitoring/{latest.pk}/" in url for url in urls)


def test_update_in_a_cancelled_period_is_not_called_provisional(planning_case):
    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    m.PlanningRiskUpdate.objects.create(
        risk=action.plan_risks.get(),
        linked_risk=risk,
        updated_by=manager,
        period=period,
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Linked during monitoring.",
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="CANCELLED")
    with override("en"):
        (provenance,) = coverage(risk, manager)["rows"][0]["provenance"]
    assert "cancelled period" in provenance and "provisional" not in provenance


def test_ask_names_planning_managers_not_plain_team_members(planning_case, user_factory):
    from core.forms import person_label
    from governance.services.risk_planning import planning_paths
    from tests.support.planning_workspace import add_team_member

    manager, _, cycle, _, need, _, _ = planning_case
    collaborator = user_factory(unit=need.unit)
    add_team_member(cycle, collaborator)
    risk = create_risk(need.unit, manager)
    ask = planning_paths(risk_only_reader(user_factory, need.unit), risk=risk)[-1]
    assert not ask.url
    assert person_label(collaborator) not in ask
