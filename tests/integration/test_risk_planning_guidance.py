from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, override

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role, UserIdentity
from governance import models as m
from governance.services import pdca
from governance.services.planning_workspace import cycle_url
from governance.services.risk_planning import coverage, planning_managers
from governance.templatetags.igovmanager import planning_relations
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


def test_monitoring_update_and_its_period_are_named_in_the_trail(planning_case, client, user_factory):
    manager, approver, _, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    update = m.PlanningRiskUpdate.objects.create(
        risk=action.plan_risks.get(),
        linked_risk=create_risk(need.unit, manager),
        updated_by=manager,
        period=period,
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Reported the risk during monitoring.",
    )
    reader = user_factory(role=Role.AUDITOR)
    UserIdentity.objects.filter(user=reader).update(preferred_language="pt-br")
    client.force_login(reader)
    span = f"{period.period_start:%d/%m/%Y}–{period.period_end:%d/%m/%Y}"
    with override("pt-br"):
        assert str(period) == f"{revision} · {span}"
        assert str(update) == f"{update.risk} · {span}"

    audit = reverse("management:audit-list")
    created = client.get(audit, {"object": str(update.pk), "type": "governance.planningriskupdate"})
    assert f"{update.risk.code}" in created.text and "object (" not in created.text
    event = created.context["page"][0]
    detail = client.get(reverse("management:audit-detail", args=[event.pk])).text
    assert span in detail and "object (" not in detail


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
    assert "still a draft" in row["reason"]
    assert row["resolution_url"] == cycle_url(
        action.plan_revision.plan.cycle, "plan", revision=action.plan_revision, section="approvals"
    )
    action.planned_start = timezone.localdate() + timedelta(days=2)
    action.save()
    row = coverage(risk, manager)["rows"][0]
    assert f"Action {action.code} starts on" in row["reason"]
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


def test_risk_links_identify_revision_and_state_without_exposing_restricted_content(
    planning_case, client, user_factory
):
    from html import escape

    from governance.services import planning

    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    planned = action.plan_risks.get()
    planned.linked_risk = risk
    planned.save()
    approve(revision, manager, approver)
    successor = planning.create_plan_revision(revision.plan, manager)
    copied = m.PlanningRisk.objects.get(plan_revision=successor, code=planned.code)
    assert copied.title == planned.title and copied.linked_risk_id == risk.pk

    for language, labels in (
        ("en", ("Risk of plan", "revision", "Approved", "Draft")),
        ("pt-br", ("Risco do plano", "revisão", "Aprovada", "Rascunho")),
        ("es", ("Riesgo del plan", "revisión", "Aprobado", "Borrador")),
    ):
        with override(language):
            links = [link for link in planning_relations(risk, manager) if link["title"] == planned.title]
            assert len(links) == 2
            for current, state in zip((revision, successor), labels[2:], strict=True):
                link = next(link for link in links if str(current.pk) in link["url"])
                assert labels[0] in link["context"]
                assert f"{labels[1]} {current.revision}" in link["context"]
                assert state in link["context"]

    client.force_login(manager)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    with override("en"):
        english_links = [link for link in planning_relations(risk, manager) if link["title"] == planned.title]
    for link in english_links:
        # Screen-reader link lists receive the same disambiguating context as the visible row.
        assert f'aria-label="{escape(link["title"])} · {escape(link["context"])}"' in response.text

    reader = risk_only_reader(user_factory, need.unit)
    m.PlanningRisk.objects.filter(pk=copied.pk).update(visibility="RESTRICTED")
    visible_links = [link for link in planning_relations(risk, reader) if link["title"] == planned.title]
    assert len(visible_links) == 1 and str(revision.pk) in visible_links[0]["url"]
    assert str(successor.pk) not in visible_links[0]["url"]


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


def test_monitoring_update_in_a_risk_journey_offers_only_corresponding_plan_risks(planning_case, client):
    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    planned = action.plan_risks.get()
    client.force_login(manager)
    create_url = reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"])

    # Entering the follow-up from this risk must not default to an unrelated plan risk.
    form = client.get(create_url, {"grc_risk": risk.pk}).context["form"]
    assert planned.pk not in form.fields["risk"].queryset.values_list("pk", flat=True)
    assert "No plan risk in this revision corresponds" in form.fields["risk"].help_text

    # A coverage path that chose the plan risk on purpose may still link them, with the warning shown.
    form = client.get(create_url, {"target": planned.pk, "linked_risk": risk.pk}).context["form"]
    assert planned.pk in form.fields["risk"].queryset.values_list("pk", flat=True)
    assert "only do so if" in form.fields["risk"].help_text


@pytest.mark.parametrize("parameter", ["grc_risk", "linked_risk"])
def test_monitoring_keeps_risks_linked_in_an_earlier_period(planning_case, client, parameter):
    manager, approver, _, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    approve(revision, manager, approver)
    first, following, *_ = revision.monitoring_periods.order_by("period_start")
    planned = action.plan_risks.get()
    m.PlanningRiskUpdate.objects.create(
        risk=planned,
        linked_risk=risk,
        updated_by=manager,
        period=first,
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Linked during the previous monitoring period.",
    )
    assert coverage(risk, manager)["state"] == "AUTHORIZED"
    client.force_login(manager)
    url = reverse("management:planning-monitoring-update-create", args=[following.pk, "risk"])
    response = client.get(url, {parameter: risk.pk})
    assert response.status_code == 200
    assert planned.pk in response.context["form"].fields["risk"].queryset.values_list("pk", flat=True)


@pytest.mark.parametrize("method,chosen_target", [("get", False), ("get", True), ("post", True)])
def test_monitoring_guidance_does_not_disclose_an_out_of_scope_risk(
    planning_case, client, other_unit, user_factory, method, chosen_target
):
    from urllib.parse import urlencode

    from core.models import RoleAssignment

    manager, approver, cycle, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    hidden = create_risk(other_unit, outsider, code="PRIVATE-OTHER-UNIT", title="Private risk title")
    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)
    monitor_role = AccessRole.objects.create(code="MONITOR_WITH_LOCAL_RISKS", name="Monitor the cycle")
    monitor_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PLANNING_MONITOR),
                "governance.planning.create",
            }
        )
    )
    RoleAssignment.objects.create(user=reader, role=monitor_role)
    cases.add_team_member(cycle, reader)
    client.force_login(reader)
    period = revision.monitoring_periods.order_by("period_start").first()
    url = reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"])
    baseline = client.get(url).context["form"]
    targets = set(baseline.fields["risk"].queryset.values_list("pk", flat=True))
    assert action.plan_risks.get().pk in targets
    assert not baseline.fields["linked_risk"].queryset.filter(pk=hidden.pk).exists()
    # UUIDs without separators and an invalid POST must keep the same authorization boundary.
    query = {"linked_risk": hidden.pk.hex if method == "post" else hidden.pk}
    if chosen_target:
        query["target"] = action.plan_risks.get().pk
    payload = (
        {
            "risk": action.plan_risks.get().pk,
            "linked_risk": hidden.pk,
            "status": "OPEN",
            "probability": 2,
            "impact": 2,
            "narrative": "A forged risk association must be refused.",
        }
        if method == "post"
        else {}
    )
    response = getattr(client, method)(url + "?" + urlencode(query), payload)
    assert response.status_code == 200
    form = response.context["form"]
    assert set(form.fields["risk"].queryset.values_list("pk", flat=True)) == targets
    if method == "post":
        assert "linked_risk" in form.errors
    else:
        assert not form["linked_risk"].value()
    assert hidden.code not in response.content.decode()
    assert hidden.title not in response.content.decode()
    assert not m.PlanningRiskUpdate.objects.filter(linked_risk=hidden).exists()


@pytest.mark.parametrize("parameter", [None, "linked_risk", "grc_risk"])
@pytest.mark.parametrize("already_linked", [False, True])
def test_monitoring_accepts_explicit_authorized_choices_despite_old_url_context(
    planning_case, client, parameter, already_linked
):
    from urllib.parse import urlencode

    manager, approver, _, _, need, revision, action = planning_case
    initial_risk = create_risk(need.unit, manager, code="URL-CONTEXT")
    selected_risk = create_risk(need.unit, manager, code="SELECTED-RISK")
    planned = action.plan_risks.get()
    if already_linked:
        planned.linked_risk = selected_risk
        planned.save()
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    client.force_login(manager)
    url = reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"])
    if parameter:
        url += "?" + urlencode({parameter: initial_risk.pk})
    response = client.post(
        url,
        {
            "risk": planned.pk,
            "linked_risk": selected_risk.pk,
            "status": "OPEN",
            "probability": 2,
            "impact": 2,
            "narrative": "Explicitly selected this plan risk and corporate risk for follow-up.",
        },
    )
    assert response.status_code == 302
    assert m.PlanningRiskUpdate.objects.get(period=period, risk=planned).linked_risk_id == selected_risk.pk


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
    assert action.plan_revision.plan.code in errors[0]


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


def test_draft_revision_whose_actions_cannot_run_today_is_explained_not_offered(planning_case):
    from governance.services.risk_planning import planning_paths

    manager, *_, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    today = timezone.localdate()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(start_date=today + timedelta(days=1))
    m.PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=2))
    # The cycle's own manager is not told to ask another planning manager.
    (note,) = planning_paths(manager, risk=risk)
    assert "starts on" in note
    # No window edit can cover today while the revision itself has not started.
    assert not note.url and "cannot authorize coverage before then" in note


def test_monitoring_update_of_a_closed_risk_is_offered_for_re_pointing(planning_case, client):
    from governance.services.risk_planning import planning_paths

    manager, approver, _, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    closed = create_risk(need.unit, manager, code="R-CLOSED", status=m.RiskStatus.CLOSED)
    period = revision.monitoring_periods.order_by("period_start").first()
    update = m.PlanningRiskUpdate.objects.create(
        risk=action.plan_risks.get(),
        linked_risk=closed,
        updated_by=manager,
        period=period,
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Reported the risk before it closed.",
    )
    risk = create_risk(need.unit, manager)
    edit = reverse("management:planning-monitoring-update-edit", args=[period.pk, "risk", update.pk])
    (path,) = [path for path in planning_paths(manager, risk=risk) if path.url and path.url.startswith(edit)]
    assert closed.code in path and "closed" in path
    client.force_login(manager)
    form = client.get(path.url).context["form"]
    assert form["linked_risk"].value() == str(risk.pk)
    # The report described the previous risk; the same risk keeps it.
    assert form["narrative"].value() == "" and form["evidence_url"].value() == ""
    assert client.get(edit).context["form"]["narrative"].value() == "Reported the risk before it closed."
    m.GovernanceRisk.objects.filter(pk=closed.pk).update(status=m.RiskStatus.OPEN)
    assert not any(url.startswith(edit) for url in _urls(planning_paths(manager, risk=risk)))


def test_approved_plan_that_cannot_run_today_offers_a_new_revision(planning_case, user_factory):
    from core.forms import person_label
    from governance.services.risk_planning import planning_paths

    manager, approver, _, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    m.PlanningAction.objects.filter(pk=action.pk).update(
        planned_start=timezone.localdate() + timedelta(days=2)
    )
    risk = create_risk(need.unit, manager)
    # The open period's update would not authorize today, so only a new revision helps.
    assert _urls(planning_paths(manager, risk=risk)) == [
        reverse("management:planning-plan-revision-create", args=[revision.plan_id])
    ]
    reader_paths = planning_paths(risk_only_reader(user_factory, need.unit), risk=risk)
    assert not _urls(reader_paths) and person_label(manager) in reader_paths[-1]


def test_unauthorized_link_keeps_the_remaining_paths_and_contacts(planning_case, user_factory):
    from core.forms import person_label

    manager, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    result = coverage(risk, reader)
    assert result["state"] == "UNAUTHORIZED"
    assert person_label(manager) in result["paths"][-1]
    # The revision already linked is explained by its row, not offered again.
    assert not any(str(revision.pk) in url for url in _urls(coverage(risk, manager)["paths"]))


def test_closed_risk_shows_its_planning_history_without_calls_to_action(planning_case, client):
    manager, *_, need, _, action = planning_case
    risk = create_risk(need.unit, manager, status=m.RiskStatus.CLOSED)
    action.governance_risks.add(risk)
    assert coverage(risk, manager)["rows"] and not coverage(risk, manager)["paths"]
    client.force_login(manager)
    content = client.get(reverse("management:risk-detail", args=[risk.pk])).content
    assert action.code.encode() in content
    assert b"Review planning authorization" not in content
    assert b"Link this risk to an authorized planning action" not in content


def test_authorized_coverage_asks_for_no_regularization(planning_case, client, user_factory):
    manager, approver, _, _, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    approve(revision, manager, approver)
    client.force_login(reader)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.context["risk_planning"]["state"] == "AUTHORIZED"
    assert b"regularize the risk" not in response.content


def test_baseline_checklist_names_why_its_commitment_cannot_authorize(planning_case, catalog_factory, client):
    from compliance.models import ComplianceProgram
    from tests.support.compliance import configured_baseline

    manager, *_, revision, action = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="REASON", name="Reason program")
    baseline, _ = configured_baseline(program, release, control, manager)
    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    client.force_login(manager)
    response = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    (planning,) = [item for item in response.context["readiness"] if item["key"] == "planning"]
    assert revision.plan.code in planning["guidance"] and "still a draft" in planning["guidance"]
    # The panel explains the same cause next to the commitment.
    assert response.content.decode().count(planning["guidance"]) == 2


def test_plan_risk_form_starts_from_the_corporate_risk(planning_case, client):
    manager, *_, need, revision, _ = planning_case
    risk = create_risk(need.unit, manager, due_date=timezone.localdate() + timedelta(days=30))
    client.force_login(manager)
    url = reverse("management:planning-content-create", args=["risk", revision.pk])
    form = client.get(url, {"linked_risk": risk.pk}).context["form"]
    copied = ("title", "description", "probability", "impact", "response", "due_date")
    assert {name: form[name].value() for name in copied} == {name: getattr(risk, name) for name in copied}
    assert form["treatment"].value() == risk.treatment_plan
    assert str(form["owner"].value()) == str(risk.owner_id)
    # Without a corporate risk the form starts empty.
    assert client.get(url).context["form"]["title"].value() is None


def test_plan_risk_form_flags_actions_outside_their_window_today(planning_case, client):
    manager, *_, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    client.force_login(manager)
    url = reverse("management:planning-content-create", args=["risk", revision.pk])
    field = client.get(url, {"linked_risk": risk.pk}).context["form"].fields["action"]
    assert "outside" not in field.label_from_instance(action)
    action.planned_start = timezone.localdate() + timedelta(days=2)
    assert "outside" in field.label_from_instance(action)


def test_re_pointing_names_the_closed_risk_only_to_who_can_see_it(planning_case, user_factory, other_unit):
    from governance.services.risk_planning import planning_paths

    manager, approver, _, _, need, revision, action = planning_case
    role = AccessRole.objects.create(code="PLAN_CONTRIBUTOR_GUIDANCE", name="Plan contributor")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE))
    )
    contributor = user_factory(role=role, unit=need.unit)
    approve(revision, manager, approver)
    planned = action.plan_risks.get()
    m.PlanningRisk.objects.filter(pk=planned.pk).update(owner=contributor)
    closed = create_risk(other_unit, manager, code="R-ELSEWHERE", status=m.RiskStatus.CLOSED)
    m.PlanningRiskUpdate.objects.create(
        risk=planned,
        linked_risk=closed,
        updated_by=manager,
        period=revision.monitoring_periods.order_by("period_start").first(),
        status="OPEN",
        probability=2,
        impact=2,
        narrative="Reported the risk before it closed.",
    )
    risk = create_risk(need.unit, manager)
    (path,) = [path for path in planning_paths(contributor, risk=risk) if path.url]
    assert closed.code not in path and "a closed risk" in path
    assert any(closed.code in path for path in planning_paths(manager, risk=risk))


def test_draft_paths_ignore_actions_the_manager_cannot_see(planning_case, user_factory):
    from governance.services.risk_planning import planning_paths

    manager, _, cycle, _, need, revision, action = planning_case
    role = AccessRole.objects.create(code="PLAN_MANAGER_GUIDANCE", name="Plan manager")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    # The cycle owner manages it, but outside the team and bodies does not read restricted content.
    owner = user_factory(role=role, unit=None)
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(owner=owner)
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    risk = create_risk(need.unit, manager)
    paths = planning_paths(owner, risk=risk)
    tie = reverse("management:planning-content-create", args=["risk", revision.pk])
    assert _urls(paths) and not any(url.startswith(tie) for url in _urls(paths))
    assert not any(action.code in path for path in paths)


def _commit_baseline(planning_case, catalog_factory, code):
    from compliance.models import ComplianceProgram
    from tests.support.compliance import configured_baseline

    manager, *_, revision, action = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code=code, name=f"{code} program")
    baseline, _ = configured_baseline(program, release, control, manager)
    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    return manager, baseline, revision, action


def test_unselected_solution_reason_links_to_the_solution(planning_case):
    *_, action = planning_case
    m.PlanningSolution.objects.filter(pk=action.solution_id).update(state="PROPOSED", selected_option=None)
    action.refresh_from_db()
    reason = pdca.authorization_reason(action)
    assert "Select the solution" in reason
    assert reason.url == reverse("management:planning-value-detail", args=["solutions", action.solution_id])


def test_baseline_checklist_links_to_the_pdca_page_of_its_commitment(planning_case, catalog_factory, client):
    manager, baseline, revision, _ = _commit_baseline(planning_case, catalog_factory, "GOTO")
    client.force_login(manager)
    response = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    (planning,) = [item for item in response.context["readiness"] if item["key"] == "planning"]
    # The draft is submitted from its approvals section.
    assert planning["url"] == cycle_url(revision.plan.cycle, "plan", revision=revision, section="approvals")


def test_started_revision_note_keeps_the_action_edit_link(planning_case):
    from governance.services.risk_planning import planning_paths

    manager, *_, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    m.PlanningAction.objects.filter(pk=action.pk).update(
        planned_start=timezone.localdate() + timedelta(days=2)
    )
    note = next(path for path in planning_paths(manager, risk=risk) if f"{action.code} starts on" in path)
    assert note.url == reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])


def test_campaign_start_on_an_uncovered_baseline_carries_the_pdca_url(planning_case, catalog_factory):
    manager, baseline, revision, _ = _commit_baseline(planning_case, catalog_factory, "START")
    with pytest.raises(ValidationError) as caught:
        pdca.require_baseline(baseline)
    (error,) = caught.value.error_list
    assert error.code == "planning_coverage"
    assert error.message.url == cycle_url(revision.plan.cycle, "plan", revision=revision, section="approvals")


def test_baseline_without_commitment_keeps_the_generic_error(planning_case, catalog_factory):
    from compliance.models import ComplianceProgram
    from tests.support.compliance import configured_baseline

    manager, *_ = planning_case
    release, control, _ = catalog_factory()
    baseline, _ = configured_baseline(
        ComplianceProgram.objects.create(code="NONE", name="None"), release, control, manager
    )
    with pytest.raises(ValidationError) as caught:
        pdca.require_baseline(baseline)
    assert not getattr(caught.value.error_list[0].message, "url", None)


def test_risk_next_action_links_the_row_reason(planning_case):
    from governance.services.risks import risk_next_action

    manager, *_, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    m.PlanningRisk.objects.filter(action=action).update(linked_risk=risk)
    m.PlanningSolution.objects.filter(pk=action.solution_id).update(state="PROPOSED", selected_option=None)
    result = risk_next_action(risk, coverage(risk, manager), can_act=True)
    urls = [issue.url for issue in result["pending"] if getattr(issue, "url", None)]
    assert reverse("management:planning-value-detail", args=["solutions", action.solution_id]) in urls


def _requested_from(asker, unit_id):
    from core.forms import person_label

    names = [person_label(user) for user in planning_managers(asker, unit_id)]
    return ", ".join(names[:3]) + ("…" if len(names) > 3 else "")


def test_risk_coverage_request_is_tracked_until_the_plan_covers_it(planning_case, client, user_factory):
    from core.forms import person_label
    from core.localization import localized_date
    from core.models import Notification
    from governance.services.grc_work import waiting_decisions

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    client.force_login(reader)
    detail = reverse("management:risk-detail", args=[risk.pk])
    url = reverse("management:risk-planning-request", args=[risk.pk])
    assert client.get(detail).context["risk_planning"]["request_url"] == url
    response = client.post(url, follow=True)
    assert person_label(manager) in [str(item) for item in response.context["messages"]][-1]
    item = m.PlanningCoverageRequest.objects.get(risk=risk, requested_by=reader, fulfilled_at=None)
    sent = Notification.objects.filter(dedup_key__startswith="planning-coverage-request:").count()
    # The request stays on the panel, and the button is gone while it is open.
    page = client.get(detail)
    shown = (
        f"Coverage requested on {localized_date(timezone.localdate())} by {person_label(reader)} "
        f"from {_requested_from(reader, need.unit_id)}."
    )
    assert (
        page.context["risk_planning"]["requests"] == [shown]
        and not page.context["risk_planning"]["request_url"]
    )
    assert url not in page.text
    again = client.post(url, follow=True)
    assert [str(message) for message in again.context["messages"]][-1] == gettext(
        "You already requested coverage on %(date)s from %(names)s."
    ) % {"date": localized_date(timezone.localdate()), "names": _requested_from(reader, need.unit_id)}
    assert Notification.objects.filter(dedup_key__startswith="planning-coverage-request:").count() == sent
    # Someone else who asks for the same risk has a request of their own.
    other = user_factory(role=AccessRole.objects.get(code="RISK_ONLY_GUIDANCE"), unit=need.unit)
    client.force_login(other)
    client.post(url)
    assert m.PlanningCoverageRequest.objects.filter(risk=risk, fulfilled_at=None).count() == 2

    # The planning managers find it in their queue, linked to the oldest request's record.
    def queued(user):
        return [entry for entry in waiting_decisions(user) if entry["label"] == "Coverage requests"]

    (entry,) = queued(manager)
    assert (entry["count"], entry["url"]) == (2, detail + "#risk-planning")
    assert queued(reader) == []
    client.force_login(manager)
    assert "Coverage requests (2)" in client.get(reverse("management:task-list")).text
    # An accepted risk is not treated, so it leaves the queue.
    m.GovernanceRisk.objects.filter(pk=risk.pk).update(response=m.RiskResponse.ACCEPT)
    assert queued(manager) == []
    m.GovernanceRisk.objects.filter(pk=risk.pk).update(response=risk.response)

    # Approving the plan that covers it fulfils the request and tells the requester.
    action.governance_risks.add(risk)
    approve(revision, manager, approver)
    assert not m.PlanningCoverageRequest.objects.filter(risk=risk, fulfilled_at=None).exists()
    item.refresh_from_db()
    notice = Notification.objects.get(recipient=reader, dedup_key=f"planning-coverage-granted:{item.pk}")
    assert notice.display_title == f"Planning coverage granted: {risk.code}"
    assert notice.link == detail + "#risk-planning"
    assert queued(manager) == []


def test_monitoring_update_fulfils_the_coverage_request_and_its_notice(planning_case, client, user_factory):
    from core.models import Notification
    from governance.services.grc_work import waiting_decisions
    from governance.services.risks import risk_next_action

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    client.force_login(reader)
    client.post(reverse("management:risk-planning-request", args=[risk.pk]))
    item = m.PlanningCoverageRequest.objects.get(risk=risk, fulfilled_at=None)
    asked = Notification.objects.get(recipient=manager, dedup_key__startswith="planning-coverage-request:")
    assert asked.read_at is None and asked.severity == "ACTION"

    def queued():
        return [e for e in waiting_decisions(manager) if e["label"] == "Coverage requests"]

    assert len(queued()) == 1
    # While the request is open, the risk's next action is the planner's, not the owner's.
    planning = coverage(risk, reader)
    next_action = risk_next_action(risk, planning, can_act=True, viewer=reader)
    assert next_action["responsible"] == _requested_from(reader, need.unit_id)
    assert next_action["can_act"] is False
    # What it lists agrees: the owner waits, with nothing to follow; the planner gets the way to cover it.
    assert next_action["pending"][0] == "Waiting for the planning managers to cover the request." and (
        next_action["pending"][0].url is None
    )
    planner = risk_next_action(risk, planning, can_act=False, viewer=manager)
    assert planner["can_act"] is True and planner["pending"][0].url
    assert (
        planner["pending"][0] == "Link the risk to an authorized planning action before starting treatment."
    )

    # The planner covers the risk by reporting it in the monitoring update.
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"]),
        {
            "risk": action.plan_risks.get().pk,
            "status": "OPEN",
            "probability": 2,
            "impact": 2,
            "linked_risk": risk.pk,
            "narrative": "Linked during monitoring.",
            "evidence_url": "",
        },
    )
    assert response.status_code == 302

    item.refresh_from_db()
    asked.refresh_from_db()
    assert item.fulfilled_at is not None and asked.read_at is not None and queued() == []
    granted = Notification.objects.get(recipient=reader, dedup_key=f"planning-coverage-granted:{item.pk}")
    assert granted.display_title == f"Planning coverage granted: {risk.code}"


def test_a_request_already_covered_leaves_the_planners_queue_before_it_is_settled(
    planning_case, user_factory
):
    from governance.services.risk_planning import coverage_requests_to_answer

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    approve(revision, manager, approver)
    item = m.PlanningCoverageRequest.objects.create(risk=risk, requested_by=reader)
    assert list(coverage_requests_to_answer(manager)) == [item]
    # Covered without any approval or save that settles requests.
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
    assert list(coverage_requests_to_answer(manager)) == []


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_monitoring_update_settles_coverage_requests_with_the_task_graph_locked_first(
    planning_case, client, user_factory
):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    approve(revision, manager, approver)
    request = m.PlanningCoverageRequest.objects.create(risk=risk, requested_by=reader)
    period = revision.monitoring_periods.order_by("period_start").first()
    client.force_login(manager)
    with (
        advisory_lock_before_rows("governance_planningcoveragerequest", GRAPH_LOCK),
        graph_before_audit(),
    ):
        response = client.post(
            reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"]),
            {
                "risk": action.plan_risks.get().pk,
                "status": "OPEN",
                "probability": 2,
                "impact": 2,
                "linked_risk": risk.pk,
                "narrative": "Linked during monitoring.",
                "evidence_url": "",
            },
        )
    assert response.status_code == 302
    request.refresh_from_db()
    assert request.fulfilled_at is not None


def _request_urgent_start(manager, action):
    return pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )


def test_nobody_is_asked_for_coverage_while_an_urgent_start_awaits_deliberation(
    planning_case, catalog_factory, client, user_factory
):
    from compliance.models import ComplianceProgram
    from governance.services.risk_planning import baseline_planning, can_request_coverage
    from tests.support.compliance import configured_baseline

    manager, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    release, control, _ = catalog_factory()
    baseline, _ = configured_baseline(
        ComplianceProgram.objects.create(code="URGENT-ASK", name="Urgent ask", unit=need.unit),
        release,
        control,
        manager,
    )
    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    role = AccessRole.objects.create(code="URGENT_BASELINE_ASKER", name="Baseline asker")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_VIEW),
            ]
        )
    )
    asker = user_factory(role=role, unit=need.unit)

    def offered():
        return (
            bool(coverage(risk, reader)["request_url"]),
            can_request_coverage(asker, baseline_planning(asker, baseline)[3], baseline=baseline),
        )

    assert offered() == (True, True)
    _request_urgent_start(manager, action)
    assert offered() == (False, False)


def test_discarding_a_revision_names_the_baselines_that_lose_planning_coverage(
    planning_case, catalog_factory, client
):
    from django.utils.translation import gettext

    from compliance.models import ComplianceProgram
    from tests.support.compliance import configured_baseline

    manager, *_, need, revision, action = planning_case
    release, control, _ = catalog_factory()
    baseline, _ = configured_baseline(
        ComplianceProgram.objects.create(code="DISCARD-BL", name="Discard", unit=need.unit),
        release,
        control,
        manager,
    )
    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-plan-revision-discard", args=[revision.plan_id, revision.pk]),
        follow=True,
    )
    flash = [str(item) for item in response.context["messages"]][-1]
    assert flash == gettext(
        "Draft revision discarded. Baselines that relied on it for planning coverage: %(names)s."
    ) % {"names": str(baseline)}


def test_coverage_request_is_refused_to_who_cannot_act_on_the_record(planning_case, client, user_factory):
    manager, *_, need, _, _ = planning_case
    risk = create_risk(need.unit, manager)
    # Sees the risk (reads it in its unit) but neither owns it nor holds the update grant.
    role = AccessRole.objects.create(code="RISK_READER_ONLY", name="Risk reader")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                c
                for c in granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE)
                if c.endswith(".read")
            ]
        )
    )
    reader = user_factory(role=role, unit=need.unit)
    client.force_login(reader)
    assert client.post(reverse("management:risk-planning-request", args=[risk.pk])).status_code == 403


def test_coverage_request_is_refused_when_the_record_needs_none(planning_case, client, user_factory):
    from core.models import Notification

    manager, approver, _, _, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    approve(revision, manager, approver)
    assert coverage(risk, reader)["state"] == "AUTHORIZED"
    client.force_login(reader)
    client.post(reverse("management:risk-planning-request", args=[risk.pk]))
    assert not Notification.objects.filter(dedup_key__startswith="planning-coverage-request:").exists()


def test_baseline_manager_asks_planning_for_coverage(planning_case, catalog_factory, client, user_factory):
    from compliance.models import ComplianceProgram
    from core.forms import person_label
    from core.localization import localized_date
    from core.models import Notification
    from governance.services.grc_work import waiting_decisions
    from tests.support.compliance import configured_baseline

    manager, *_, need, _, _ = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="ASKS", name="Asks", unit=need.unit)
    baseline, _ = configured_baseline(program, release, control, manager)
    role = AccessRole.objects.create(code="BASELINE_ASKER", name="Baseline asker")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_VIEW),
            ]
        )
    )
    asker = user_factory(role=role, unit=need.unit)
    client.force_login(asker)
    url = reverse("compliance:baseline-planning-request", args=[baseline.pk])
    detail = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    assert detail.context["planning_request_url"] == url
    client.post(url)
    notice = Notification.objects.get(
        recipient=manager, dedup_key__startswith=f"planning-coverage-request:{baseline.pk}:"
    )
    # The baseline's name is stored as a recipe, so a reader in another language sees it translated.
    with override("pt-br"):
        assert "revisão" in notice.display_title and "revision" not in notice.display_title
    item = m.PlanningCoverageRequest.objects.get(baseline=baseline, requested_by=asker, fulfilled_at=None)
    detail = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    assert not detail.context["planning_request_url"] and url not in detail.text
    assert detail.context["planning_requests"] == [
        f"Coverage requested on {localized_date(timezone.localdate())} by {person_label(asker)} "
        f"from {_requested_from(asker, need.unit_id)}."
    ]
    (entry,) = [e for e in waiting_decisions(manager) if e["label"] == "Coverage requests"]
    assert entry["url"] == reverse("compliance:baseline-detail", args=[baseline.pk])
    # An urgent start approved for the commitment that covers it fulfils the request too.
    action = planning_case[6]
    m.PlanningManagementCommitment.objects.create(
        plan_revision=action.plan_revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    pdca.decide_authorization(
        actor=planning_case[1],
        authorization=_request_urgent_start(manager, action),
        approve=True,
        reference="URG-COVER",
        evidence_url="https://minutes.example.invalid/urgency-cover",
    )
    item.refresh_from_db()
    assert item.fulfilled_at
    assert Notification.objects.filter(
        recipient=asker, dedup_key=f"planning-coverage-granted:{item.pk}"
    ).exists()


def test_baseline_coverage_request_is_refused_when_planning_is_ready(
    planning_case, catalog_factory, client, user_factory
):
    from compliance.models import ComplianceProgram
    from core.models import Notification
    from tests.support.compliance import configured_baseline

    manager, approver, _, _, need, revision, action = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="READY", name="Ready", unit=need.unit)
    baseline, _ = configured_baseline(program, release, control, manager)
    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="IT services",
        expected_result="Effective controls",
        verification_method="Quarterly assessments with evidence",
        resources="Existing team, no additional cost",
    )
    approve(revision, manager, approver)
    role = AccessRole.objects.create(code="BASELINE_READY_ASKER", name="Baseline asker")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_VIEW),
                *granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE),
            ]
        )
    )
    asker = user_factory(role=role, unit=need.unit)
    client.force_login(asker)
    detail = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
    assert detail.context["planning_references"] and not detail.context["planning_request_url"]
    client.post(reverse("compliance:baseline-planning-request", args=[baseline.pk]))
    assert not Notification.objects.filter(dedup_key__startswith="planning-coverage-request:").exists()


def test_planning_link_of_baseline_and_campaign_start_stays_reachable_for_non_planners(
    planning_case, catalog_factory, client, user_factory
):
    from compliance.models import BaselineState
    from tests.support.procedure_helpers import prepare_procedures

    manager, baseline, revision, action = _commit_baseline(planning_case, catalog_factory, "REACH")
    m.PlanningAction.objects.filter(pk=action.pk).update(
        planned_start=timezone.localdate() + timedelta(days=2)
    )
    edit_url = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    pdca_url = reverse("management:planning-pdca", args=[revision.pk])
    baseline.__class__.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
    baseline.program.current_baseline = baseline
    baseline.program.unit = planning_case[4].unit
    baseline.program.save(update_fields=["current_baseline", "unit"])
    prepare_procedures(baseline.program)
    role = AccessRole.objects.create(code="PROGRAM_ONLY_REACH", name="Program manager")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_VIEW),
            ]
        )
    )
    outsider = user_factory(role=role, unit=planning_case[4].unit)
    today = timezone.localdate()
    data = {
        "name": "C",
        "starts_on": today,
        "due_date": today + timedelta(days=5),
        "controls": [baseline.controls.get().pk],
    }

    def start_link(user):
        client.force_login(user)
        response = client.post(reverse("compliance:campaign-create", args=[baseline.program_id]), data)
        return response.context["planning_url"]

    assert start_link(manager) == edit_url
    assert start_link(outsider) == pdca_url
    baseline.__class__.objects.filter(pk=baseline.pk).update(state=BaselineState.DRAFT)
    for user, expected in ((manager, edit_url), (outsider, pdca_url)):
        client.force_login(user)
        response = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
        (planning,) = [item for item in response.context["readiness"] if item["key"] == "planning"]
        assert planning["url"] == expected


def test_coverage_row_lists_every_pending_item_of_the_action_at_once(planning_case, client, user_factory):
    manager, _, cycle, _, need, revision, action = planning_case
    type(cycle.template).objects.filter(pk=cycle.template_id).update(require_resource_envelopes=True)
    m.PlanningAction.objects.filter(pk=action.pk).update(
        execution_scope="", monitoring_method="", handover_requirements="", estimated_person_days=None
    )
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    action.governance_risks.add(risk)
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    expected = [
        "Describe the authorized execution scope.",
        f"Define monitoring and evaluation for action {action.code}.",
        f"Define operational handover requirements for action {action.code}.",
        f"Estimate the person-days required by action {action.code}.",
    ]
    (row,) = coverage(risk, manager)["rows"]
    links = {str(item): item.url for item in row["pending"]}
    assert all(links.get(text) == edit for text in expected), links
    client.force_login(manager)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert f"Pending items for this action ({len(row['pending'])})" in page
    assert all(text in page for text in expected)
    # Whoever cannot edit the revision reads the cause, not a checklist they cannot follow.
    assert coverage(risk, reader)["rows"][0]["pending"] == []


def test_a_planner_who_edits_the_cycle_is_not_told_to_ask_for_coverage(planning_case, user_factory):
    manager, *_, need, _, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk = create_risk(need.unit, reader)
    # The only draft revision already covers the risk, so no path offers a link.
    action.governance_risks.add(risk)
    planner = coverage(risk, manager)
    assert not any(path.startswith("Ask") for path in planner["paths"])
    assert not planner["request_url"]
    # The risk's manager without planning access still asks the planning managers.
    assert coverage(risk, reader)["request_url"]
    # A cycle no longer worked on does not make its planner the one who covers the risk.
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DISCARDED")
    past = coverage(risk, manager)
    assert past["paths"][-1].asks and past["request_url"]


def test_coverage_checklist_keeps_the_authorization_cause_beside_the_fixes(planning_case):
    manager, *_, need, revision, action = planning_case
    m.PlanningAction.objects.filter(pk=action.pk).update(
        planned_start=timezone.localdate() + timedelta(days=2), handover_requirements=""
    )
    risk = create_risk(need.unit, manager)
    action.governance_risks.add(risk)
    (row,) = coverage(risk, manager)["rows"]
    # The window keeps blocking once the handover is filled in, so it is listed with the fix.
    pending = [str(item) for item in row["pending"]]
    assert f"Define operational handover requirements for action {action.code}." in pending
    assert str(row["reason"]) in pending
    assert "The plan revision still needs its required deliberations." in pending
    assert any("Execution window:" in item for item in pending)
    assert "starts on" in row["reason"]
    assert any(item.url == row["reason"].url for item in row["pending"])


def test_draft_revision_reason_stays_reachable_for_non_planners(
    planning_case, catalog_factory, client, user_factory
):
    from compliance.models import BaselineState

    manager, baseline, revision, action = _commit_baseline(planning_case, catalog_factory, "DRAFTREACH")
    baseline.program.unit = planning_case[4].unit
    baseline.program.save(update_fields=["unit"])
    assert "still a draft" in pdca.authorization_reason(action)
    baseline.__class__.objects.filter(pk=baseline.pk).update(state=BaselineState.DRAFT)
    role = AccessRole.objects.create(code="PROGRAM_ONLY_DRAFT", name="Program manager")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.COMPLIANCE_VIEW),
            ]
        )
    )
    outsider = user_factory(role=role, unit=planning_case[4].unit)
    for user in (manager, outsider):
        client.force_login(user)
        response = client.get(reverse("compliance:baseline-detail", args=[baseline.pk]))
        (planning,) = [item for item in response.context["readiness"] if item["key"] == "planning"]
        # The draft's "submit it" link opens the cycle page, readable by whoever reads the commitment.
        assert "approvals" in planning["url"] and client.get(planning["url"]).status_code == 200


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_settling_coverage_requests_locks_the_task_graph_first(planning_case, user_factory):
    from django.db import transaction

    from governance.services.planning import decide_plan_revision, submit_plan_revision
    from tests.support.lock_order import (
        GRAPH_LOCK,
        advisory_lock_before_rows,
        architecture_before_graph,
        graph_before_audit,
    )
    from tests.support.planning import _decision

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    first, second = create_risk(need.unit, reader), create_risk(need.unit, reader, code="R-02")
    action.governance_risks.add(first)
    pending = m.PlanningCoverageRequest.objects.create(risk=first, requested_by=reader)
    # Settling writes request rows and the audit trail inside each approval: graph lock first.
    with (
        advisory_lock_before_rows("governance_planningcoveragerequest", GRAPH_LOCK),
        graph_before_audit(),
    ):
        pdca.decide_authorization(
            actor=approver,
            authorization=_request_urgent_start(manager, action),
            approve=True,
            reference="URG-LOCK",
            evidence_url="https://minutes.example.invalid/urgency-lock",
        )
    action.governance_risks.add(second)
    later = m.PlanningCoverageRequest.objects.create(risk=second, requested_by=reader)
    submit_plan_revision(revision, manager, approver)
    revision.refresh_from_db()
    decide_plan_revision(revision, approver, **_decision("LOCK-APPRAISAL"))
    revision.refresh_from_db()
    with (
        # Only the approval transaction needs the architecture lock. Its
        # after-commit task reconciliation starts an independent graph-only
        # transaction, checked separately by the canonical lock-order guard.
        transaction.atomic(),
        advisory_lock_before_rows("governance_planningcoveragerequest", GRAPH_LOCK),
        advisory_lock_before_rows("governance_ictplanrevision", GRAPH_LOCK),
        graph_before_audit(),
        # Submit and the other planning commands take the architecture lock before the graph lock.
        architecture_before_graph(),
    ):
        decide_plan_revision(revision, approver, **_decision("LOCK-FINAL"))
    assert not m.PlanningCoverageRequest.objects.filter(pk__in=[pending.pk, later.pk], fulfilled_at=None)


def test_daily_planning_job_settles_coverage_that_starts_after_the_approval(
    planning_case, user_factory, monkeypatch
):
    from core.models import Notification
    from governance.services.planning import schedule_planning_alerts

    manager, approver, *_, need, revision, action = planning_case
    reader = risk_only_reader(user_factory, need.unit)
    risk, accepted = create_risk(need.unit, reader), create_risk(need.unit, reader, code="R-02")
    start = timezone.localdate() + timedelta(days=2)
    m.PlanningAction.objects.filter(pk=action.pk).update(planned_start=start)
    action.governance_risks.add(risk)
    waiting = m.PlanningCoverageRequest.objects.create(risk=risk, requested_by=reader)
    stale = m.PlanningCoverageRequest.objects.create(risk=accepted, requested_by=reader)
    approve(revision, manager, approver)
    # Approved, but the action only runs from its planned start: nothing is covered yet.
    assert m.PlanningCoverageRequest.objects.filter(pk=waiting.pk, fulfilled_at=None).exists()
    m.GovernanceRisk.objects.filter(pk=accepted.pk).update(response=m.RiskResponse.ACCEPT)
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: start)
    schedule_planning_alerts()
    waiting.refresh_from_db()
    stale.refresh_from_db()
    assert waiting.fulfilled_at and stale.fulfilled_at
    granted = Notification.objects.filter(
        recipient=reader, dedup_key__startswith="planning-coverage-granted:"
    )
    # A record that no longer needs coverage is closed without telling anyone it was granted.
    assert list(granted.values_list("dedup_key", flat=True)) == [f"planning-coverage-granted:{waiting.pk}"]


def test_continuity_plan_coverage_request_is_created_and_fulfilled_on_approval(
    planning_case, client, user_factory
):
    from core.models import RoleAssignment
    from tests.support.governance_oversight import reference

    manager, approver, *_, need, revision, action = planning_case
    continuity_role, _ = AccessRole.objects.get_or_create(
        code="CONT_COVERAGE_REQ_TEST", name="Continuity coverage requester"
    )
    continuity_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.CONTINUITY_MANAGE))
    )
    owner = user_factory(role=Role.VIEWER, unit=need.unit)
    RoleAssignment.objects.create(user=owner, role=continuity_role, unit=need.unit)

    service = m.Service.objects.create(
        name="Continuity service",
        service_type=m.ServiceType.BUSINESS,
        description="Critical business service",
        unit=need.unit,
    )
    plan = m.ContinuityPlan.objects.create(
        code="PC-REQ-01",
        title="Disaster recovery plan",
        service=service,
        unit=need.unit,
        owner=owner,
        strategy=reference(m.ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Site outage.",
        recovery_procedure="Failover and restore.",
        communication_plan="Notify stakeholders.",
        next_review=timezone.localdate() + timedelta(days=180),
    )

    client.force_login(owner)
    response = client.post(
        reverse("management:continuity-planning-request", args=[plan.pk]),
        {"reason": "Cover continuity exercise in annual PDTIC"},
    )
    assert response.status_code == 302
    coverage_request = m.PlanningCoverageRequest.objects.get(
        continuity_plan=plan, requested_by=owner, fulfilled_at__isnull=True
    )

    m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        continuity_plan=plan,
        scope="Annual continuity drill",
        expected_result="Recovery objectives verified",
        verification_method="Exercise report",
        resources="Action budget",
    )
    approve(revision, manager, approver)
    coverage_request.refresh_from_db()
    assert coverage_request.fulfilled_at is not None
