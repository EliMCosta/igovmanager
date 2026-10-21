from datetime import date, timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from core.models import OrganizationUnit
from governance.models import ICTPlanRevision, PlanningCycle, PlanningTemplate
from governance.services.planning import (
    create_next_tactical_plan,
    create_plan_revision,
    plan_revision_defaults,
)
from governance.services.planning_assurance import create_tactical_plan
from governance.services.planning_workspace import cycle_url
from tests.support.client import institutional_url, without_analysis, without_analysis_html
from tests.support.planning import _approved_foundation, _cycle, _tactical_plan

pytestmark = pytest.mark.django_db


@pytest.fixture
def separate_case(user_factory, unit):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    cycle.refresh_from_db()
    return manager, cycle, foundation


def strategy_for(case):
    manager, cycle, foundation = case
    plan = cycle.plans.get(kind="STRATEGIC")
    revision = create_plan_revision(
        plan, manager, start_date=date(2026, 1, 1), presentation="Strategy", introduction="Direction"
    )
    # Focus these tests on lifecycle/date behavior; approval gates have their own integration suite.
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    plan.current_revision = revision
    plan.save()
    revision.refresh_from_db()
    return revision


def test_defaults_use_calendar_years_and_optional_policy(separate_case):
    manager, cycle, _ = separate_case
    assert PlanningCycle().mode == "SEPARATE"
    assert PlanningTemplate().minimum_tactical_months is None
    plan = cycle.plans.get(kind="STRATEGIC")
    defaults = plan_revision_defaults(plan, start_date=date(2024, 2, 29))
    assert defaults["end_date"] == date(2029, 2, 28)
    assert defaults["next_review"] == date(2025, 2, 28)
    strategy = strategy_for(separate_case)
    assert strategy.end_date == date(2030, 12, 31)
    tactical = _tactical_plan(cycle)
    defaults = plan_revision_defaults(tactical, start_date=date(2028, 1, 1))
    assert defaults["end_date"] == date(2028, 12, 31)
    assert defaults["strategic_plan_revision"] == strategy


def test_api_and_web_share_creation_defaults(client, separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    client.force_login(manager)
    form = client.get(reverse("management:planning-plan-revision-create", args=[plan.pk])).context["form"]
    api = APIClient()
    api.force_authenticate(manager)
    result = api.post(
        reverse("ictplanrevision-list"),
        {
            "plan": str(plan.pk),
            "semver": "0.1.0-alpha.1",
            "presentation": "Annual delivery",
            "introduction": "Actions",
        },
        format="json",
    )
    assert result.status_code == 201, result.data
    assert result.data["start_date"] == form.initial["start_date"].isoformat()
    assert result.data["end_date"] == form.initial["end_date"].isoformat()
    duplicate = api.post(
        reverse("ictplanrevision-list"),
        {
            "plan": str(plan.pk),
            "semver": "0.1.0-alpha.1",
            "presentation": "Duplicate",
            "introduction": "Actions",
        },
        format="json",
    )
    assert duplicate.status_code == 400


def test_next_period_keeps_previous_identity_and_requires_strategy_horizon(separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    first = create_plan_revision(
        plan, manager, start_date=date(2026, 1, 1), presentation="Annual", introduction="Delivery"
    )
    ICTPlanRevision.objects.filter(pk=first.pk).update(state="APPROVED")
    plan.current_revision = first
    plan.save()
    second = create_next_tactical_plan(plan, manager, code="TACT-2027", title="Delivery 2027")
    assert second.plan_id != first.plan_id
    assert second.plan.unit_id == plan.unit_id
    assert second.start_date == date(2027, 1, 1)
    assert second.end_date == date(2027, 12, 31)
    plan.refresh_from_db()
    assert plan.current_revision_id == first.pk
    count = cycle.plans.count()
    with pytest.raises(ValidationError):
        create_next_tactical_plan(
            plan, manager, code="TACT-2031", title="Outside strategy", start_date=date(2031, 1, 1)
        )
    assert cycle.plans.count() == count
    with pytest.raises(ValidationError):
        create_next_tactical_plan(plan, manager, code="TACT-2027", title="Duplicate")


def test_tactical_plans_belong_to_one_unit_without_overlapping_periods(
    separate_case, unit, other_unit, user_factory
):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    body = cycle.final_body
    with pytest.raises(ValidationError) as missing:
        create_tactical_plan(manager, cycle, "TACT-NONE", "No unit", body, None)
    assert "unit" in missing.value.message_dict
    inactive = OrganizationUnit.objects.create(code="OFF", name="Inactive", active=False)
    with pytest.raises(ValidationError):
        create_tactical_plan(manager, cycle, "TACT-OFF", "Inactive", body, inactive)
    strategic = cycle.plans.get(kind="STRATEGIC")
    strategic.unit = unit
    with pytest.raises(ValidationError):
        strategic.full_clean()
    values = {"presentation": "Annual", "introduction": "Delivery"}
    create_plan_revision(_tactical_plan(cycle, unit), manager, start_date=date(2026, 1, 1), **values)
    # Another unit may cover the same period.
    create_plan_revision(_tactical_plan(cycle, other_unit), manager, start_date=date(2026, 1, 1), **values)
    overlapping = create_tactical_plan(manager, cycle, "TACT-LATE", "Same unit", body, unit)
    with pytest.raises(ValidationError) as overlap:
        create_plan_revision(overlapping, manager, start_date=date(2026, 6, 1), **values)
    assert "end_date" in overlap.value.message_dict
    create_plan_revision(overlapping, manager, start_date=date(2027, 1, 1), **values)

    selected = _cycle(
        mode="SEPARATE", manager=manager, approver=user_factory(superuser=True), unit=unit, suffix="SEL"
    )
    assert list(selected.plans.filter(kind="TACTICAL").values_list("code", "unit")) == [
        (f"{selected.code}-TACT-{unit.code}", unit.pk)
    ]
    with pytest.raises(ValidationError) as outside:
        create_tactical_plan(manager, selected, "TACT-OUT", "Outside scope", selected.final_body, other_unit)
    assert "unit" in outside.value.message_dict


def test_custom_minimum_and_on_demand_revision(separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    cycle.template.minimum_tactical_months = 24
    cycle.template.save()
    with pytest.raises(ValidationError):
        create_plan_revision(
            plan, manager, start_date=date(2026, 1, 1), presentation="Annual", introduction="Delivery"
        )
    first = create_plan_revision(
        plan,
        manager,
        start_date=date(2026, 1, 1),
        end_date=date(2027, 12, 31),
        presentation="Annual",
        introduction="Delivery",
    )
    ICTPlanRevision.objects.filter(pk=first.pk).update(state="APPROVED")
    plan.current_revision = first
    plan.save()
    changed = create_plan_revision(plan, manager)
    assert (changed.start_date, changed.end_date) == (first.start_date, first.end_date)
    assert changed.next_review == first.next_review
    assert changed.predecessor_id == first.pk
    assert changed.plan_id == first.plan_id


def test_focus_does_not_select_another_plans_revision(client, separate_case, user_factory):
    manager, cycle, _ = separate_case
    strategy = strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    tactical = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    client.force_login(manager)
    response = client.get(cycle_url(cycle, plan=strategy.plan))
    assert response.status_code == 200
    assert response.context["revision"].pk == strategy.pk
    assert (
        client.get(
            reverse("management:planning-strategy-detail", args=[strategy.plan_id])
            + f"?revision={tactical.pk}"
        ).status_code
        == 404
    )
    assert client.get(reverse("management:planning-list") + "?year=broken").status_code == 404
    assert client.get(reverse("management:planning-list")).status_code == 200
    outsider = user_factory(role=None)
    with pytest.raises(PermissionDenied):
        create_plan_revision(plan, outsider)
    client.force_login(outsider)
    assert client.get(cycle_url(cycle, plan=plan)).status_code in {403, 404}


def test_hashed_planning_evidence_uses_current_access_link(django_assert_num_queries):
    import hashlib

    from compliance.models import EvidenceArtifact, EvidenceKind

    source = "/manage/governance/planning/value/needs/?cycle=abc#results"
    artifact = EvidenceArtifact(
        kind=EvidenceKind.LINK, url=source, sha256=hashlib.sha256(source.encode()).hexdigest()
    )
    artifact._prefetched_objects_cache = {"collectedexecutionevidence_set": []}
    original = artifact.url, artifact.sha256
    with django_assert_num_queries(0):
        assert artifact.access_url == "/manage/management/planning/value/needs/?cycle=abc#results"
    assert (without_analysis(artifact.url), artifact.sha256) == original
    artifact.url = "https://external.example" + source
    assert artifact.access_url == without_analysis(artifact.url)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_revision_creation_has_one_winner(separate_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    manager, cycle, _ = separate_case
    plan = cycle.plans.get(kind="STRATEGIC")
    barrier = Barrier(2)

    def create():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            create_plan_revision(plan, manager, presentation="Strategy", introduction="Direction")
            return "created"
        except ValidationError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == ["created", "rejected"]
    assert plan.revisions.count() == 1


@pytest.mark.parametrize("coordinated", [False, True])
def test_annual_strategy_review_only_clones_tactics_when_requested(separate_case, coordinated):
    from governance.services.planning import clone_annual_cycle

    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    cycle.template.maximum_review_interval_months = 24
    cycle.template.save()
    plan = _tactical_plan(cycle)
    tactical = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
    plan.current_revision = tactical
    plan.save()
    _, revisions = clone_annual_cycle(cycle, manager, coordinated=coordinated)
    assert {r.plan.kind for r in revisions} == ({"STRATEGIC", "TACTICAL"} if coordinated else {"STRATEGIC"})
    assert next(r for r in revisions if r.plan.kind == "STRATEGIC").next_review == date(2028, 1, 1)
    plan.refresh_from_db()
    assert plan.current_revision_id == tactical.pk


def test_a_strategy_draft_says_its_approval_takes_the_tactical_plan_without_draft_out_of_force(
    client, separate_case
):
    import re

    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    tactical = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
    plan.current_revision = tactical
    plan.save()
    client.force_login(manager)
    # The annual review opens the tactical drafts too unless unchecked (R9-PLAN-02).
    page = client.get(reverse("management:planning-clone-annual", args=[cycle.pk])).content.decode()
    assert re.search(r'<input[^>]*name="coordinated"[^>]*checked', page)
    strategy = create_plan_revision(cycle.plans.get(kind="STRATEGIC"), manager)
    approvals = cycle_url(cycle, "plan", revision=strategy, section="approvals")
    # A tactical plan the new strategy holds stays in force until its successor is approved: nothing to warn.
    assert "out of force" not in client.get(approvals).content.decode()
    # One it no longer holds (here, its period overruns the new strategy's) leaves force on approval.
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(end_date=tactical.end_date - timedelta(days=1))
    notice = (
        f"Approving this revision takes {plan.code} revision {tactical.revision} out of force until a new "
        "tactical revision is approved: open its draft first so it follows the new strategy."
    )
    page = client.get(approvals).content.decode()
    assert notice in page and reverse("management:planning-plan-revision-create", args=[plan.pk]) in page
    # Its draft open, the draft follows the new strategy; the plan is still out of force until it is approved.
    create_plan_revision(plan, manager)
    page = client.get(approvals).content.decode()
    assert notice not in page
    assert (
        f"Approving this revision takes {plan.code} revision {tactical.revision} out of force until its draft, "
        "which follows the new strategy, is approved."
    ) in page


def test_a_tactical_plan_taken_out_of_force_by_the_strategy_leads_to_its_draft(client, separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    tactical = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    # Seed: superseded with no version in force, as a strategy approval leaves it (R9-PLAN-02).
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="SUPERSEDED")
    client.force_login(manager)
    create = reverse("management:planning-plan-revision-create", args=[plan.pk])
    # Its card and its plan tab say why and lead to the draft, not to the inventory (R9-PLAN-05).
    for tab in ("overview", "plan"):
        html = client.get(cycle_url(cycle, tab, plan=plan)).content.decode()
        assert "No revision in force since the strategy changed: open its draft." in html
        assert f'href="{create}?' in html and "After you approve the inventory" not in html
    # Inside the open draft, the card only says what brings the plan back (R10-PLAN-03).
    create_plan_revision(plan, manager)
    html = client.get(cycle_url(cycle, "overview", plan=plan)).content.decode()
    assert "No revision in force until this draft is approved." in html
    assert "Open tactical draft" not in html


def test_new_routes_retire_moved_paths(client, separate_case):
    manager, _, _ = separate_case
    client.force_login(manager)
    assert client.get("/manage/governance/planning/").status_code == 404
    assert client.get("/manage/governance/planning/value/needs/").status_code == 404
    assert client.get("/manage/management/planning/").status_code == 404
    assert client.get("/manage/management/strategy/").status_code == 200
    assert client.get("/manage/management/planning/value/needs/").status_code == 200


def test_tactical_workspace_respects_existing_planning_module_switch(client, separate_case):
    from core.models import ModuleConfiguration

    manager, cycle, _ = separate_case
    plan = _tactical_plan(cycle)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["planning-cycles"]})
    client.force_login(manager)
    for route, args in (
        ("planning-list", []),
        ("planning-tactical-detail", [plan.pk]),
        ("planning-next-tactical", [plan.pk]),
        ("planning-value-list", ["needs"]),
    ):
        assert client.get(reverse("management:" + route, args=args)).status_code == 403


def test_web_revision_suggests_next_version_and_preserves_period(client, separate_case):
    from urllib.parse import parse_qs, urlsplit

    manager, cycle, _ = separate_case
    first = strategy_for(separate_case)
    client.force_login(manager)
    url = (
        reverse("management:planning-plan-revision-create", args=[first.plan_id])
        + f"?q=Delivery&year=2026&revision={first.pk}"
    )
    form = client.get(url).context["form"]
    assert form["semver"].value() != first.semver
    values = {name: field.value() for name, field in ((name, form[name]) for name in form.fields)}
    values = {name: value for name, value in values.items() if value is not None}
    result = client.post(url, values)
    assert result.status_code == 302
    query = parse_qs(urlsplit(result.url).query)
    assert query["q"] == ["Delivery"] and query["year"] == ["2026"]
    second = first.plan.revisions.get(state="DRAFT")
    assert second.predecessor_id == first.pk
    assert query["revision"] == [str(second.pk)]
    assert (second.start_date, second.end_date) == (first.start_date, first.end_date)


def test_tactical_signed_artifact_form_returns_to_selected_revision(client, separate_case):
    from urllib.parse import parse_qs, urlsplit

    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    revision = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-artifact-upload", args=[revision.pk]), {"q": "Annual", "year": "2026"}
    )
    assert response.status_code == 200
    destination = urlsplit(response.context["cancel_url"])
    assert destination.path == reverse("management:planning-tactical-detail", args=[plan.pk])
    assert parse_qs(destination.query) == {
        "tab": ["versions"],
        "revision": [str(revision.pk)],
        "q": ["Annual"],
        "year": ["2026"],
    }
    assert client.get(response.context["cancel_url"]).context["revision"].pk == revision.pk
    authority = client.get(
        reverse("management:planning-authority", args=[plan.pk]),
        {"revision": str(revision.pk), "q": "Annual"},
    )
    assert authority.status_code == 200
    assert urlsplit(authority.context["cancel_url"]).path == destination.path
    assert parse_qs(urlsplit(authority.context["cancel_url"]).query)["revision"] == [str(revision.pk)]


def test_plan_api_commands_keep_the_cycle_and_return_revision(separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    first = create_plan_revision(
        plan, manager, start_date=date(2026, 1, 1), presentation="Annual", introduction="Delivery"
    )
    ICTPlanRevision.objects.filter(pk=first.pk).update(state="APPROVED")
    plan.current_revision = first
    plan.save()
    api = APIClient()
    api.force_authenticate(manager)
    result = api.post(
        reverse("ictplan-next-tactical-plan", args=[plan.pk]),
        {"code": "NEXT-API", "title": "Next annual plan"},
        format="json",
    )
    assert result.status_code == 201, result.data
    created = ICTPlanRevision.objects.get(pk=result.data["id"])
    assert created.plan.cycle_id == cycle.pk
    assert created.plan_id != plan.pk
    result = api.post(reverse("ictplan-revise", args=[plan.pk]), {"semver": "0.1.0-alpha.2"}, format="json")
    assert result.status_code == 201, result.data
    assert str(result.data["predecessor"]) == str(first.pk)


def test_dashboard_approved_plan_drilldown_includes_both_horizons(client, separate_case):
    manager, cycle, _ = separate_case
    strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    revision = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    plan.current_revision = revision
    plan.save()
    client.force_login(manager)
    result = client.get(reverse("management:planning-list"), {"focus": "approved-plans"})
    plans = [plan for cycle in result.context["cycles"] for plan in cycle.plan_rows]
    assert {p.kind for p in plans} == {"STRATEGIC", "TACTICAL"}
    for item in plans:
        assert client.get(item.workspace_url).status_code == 200


def test_invalid_review_date_and_incomplete_web_dates_fail_clearly(client, separate_case):
    manager, cycle, _ = separate_case
    strategy = strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    with pytest.raises(ValidationError):
        create_plan_revision(
            plan,
            manager,
            start_date=date(2026, 1, 1),
            next_review=date(2025, 12, 31),
            presentation="Annual",
            introduction="Delivery",
        )
    client.force_login(manager)
    result = client.post(
        reverse("management:planning-plan-revision-create", args=[plan.pk]),
        {
            "semver": "0.1.0-alpha.1",
            "strategic_plan_revision": str(strategy.pk),
            "start_date": "2026-01-01",
            "next_review": "2026-12-31",
            "presentation": "Annual",
            "introduction": "Delivery",
        },
    )
    assert result.status_code == 200
    assert "end_date" in result.context["form"].errors
    assert not plan.revisions.exists()


@pytest.mark.parametrize("encoding", ["json", "multipart", "form"])
def test_revise_api_accepts_supported_encodings(separate_case, encoding):
    from urllib.parse import urlencode

    manager, _, _ = separate_case
    source = strategy_for(separate_case)
    api = APIClient()
    api.force_authenticate(manager)
    values = {
        "plan": "ignored-client-plan",
        "semver": "0.1.0-alpha.2",
        "start_date": source.start_date.isoformat(),
        "presentation": "Revised strategy",
    }
    options = {"format": encoding}
    if encoding == "form":
        values = urlencode(values)
        options = {"content_type": "application/x-www-form-urlencoded"}
    result = api.post(reverse("ictplan-revise", args=[source.plan_id]), values, **options)
    assert result.status_code == 201, result.data
    revision = ICTPlanRevision.objects.get(pk=result.data["id"])
    assert revision.plan_id == source.plan_id
    assert revision.predecessor_id == source.pk
    assert revision.presentation == "Revised strategy"
    assert revision.start_date == source.start_date


@pytest.mark.parametrize("change", [None, "window", "budget"])
def test_a_tactical_revision_stays_in_force_while_each_new_strategy_holds_it(separate_case, change):
    from governance.models import PlanningAction, PlanningBudgetItem
    from governance.services.planning import _retarget_dependent_tactical, tactical_holds
    from tests.support.planning import _strategic_content, _tactical_content

    manager, cycle, foundation = separate_case
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    tactical_plan = _tactical_plan(cycle)
    strategy = create_plan_revision(
        strategic_plan,
        manager,
        start_date=date(2026, 1, 1),
        presentation="Strategy",
        introduction="Direction",
    )
    objective, _ = _strategic_content(strategy, manager)
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(state="APPROVED")
    strategic_plan.current_revision = strategy
    strategic_plan.save()
    tactical = create_plan_revision(
        tactical_plan, manager, start_date=date(2026, 1, 1), presentation="Annual", introduction="Delivery"
    )
    action, *_ = _tactical_content(tactical, objective, foundation.need_campaign.needs.get(), manager)
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
    tactical_plan.current_revision = tactical
    tactical_plan.save()

    def approve_new_strategy():
        current = strategic_plan.current_revision
        revision = create_plan_revision(strategic_plan, manager)
        macro = PlanningAction.objects.get(plan_revision=revision)
        # A narrower window or a smaller budget than the tactical revision uses no longer holds it.
        if change == "window":
            PlanningAction.objects.filter(pk=macro.pk).update(
                planned_start=action.planned_start + timedelta(days=1)
            )
        if change == "budget":
            PlanningBudgetItem.objects.filter(plan_revision=revision, action=macro).update(planned_amount=1)
        ICTPlanRevision.objects.filter(pk=current.pk).update(state="SUPERSEDED")
        ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
        revision.refresh_from_db()
        strategic_plan.current_revision = revision
        strategic_plan.save()
        _retarget_dependent_tactical(revision, manager)
        tactical_plan.refresh_from_db()
        return revision

    approve_new_strategy()
    if change:
        assert tactical_plan.current_revision_id is None
        return
    assert tactical_plan.current_revision_id == tactical.pk
    # Two strategies on, it still holds through the macro-action's lineage.
    third = approve_new_strategy()
    assert tactical_plan.current_revision_id == tactical.pk
    assert tactical_holds(tactical, third)


@pytest.mark.parametrize("missing_macro", [False, True])
def test_revise_invalidated_tactical_preserves_lineage_and_realigns_content(
    client, separate_case, missing_macro
):
    from governance.models import PlanningAction
    from governance.services.planning import _retarget_dependent_tactical
    from tests.support.planning import _strategic_content, _tactical_content

    manager, cycle, foundation = separate_case
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    tactical_plan = _tactical_plan(cycle)
    strategy = create_plan_revision(
        strategic_plan,
        manager,
        start_date=date(2026, 1, 1),
        presentation="Strategy",
        introduction="Direction",
    )
    objective, indicator = _strategic_content(strategy, manager)
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(state="APPROVED")
    strategy.refresh_from_db()
    strategic_plan.current_revision = strategy
    strategic_plan.save()
    source = create_plan_revision(
        tactical_plan, manager, start_date=date(2026, 1, 1), presentation="Annual", introduction="Delivery"
    )
    need = foundation.need_campaign.needs.get()
    action, *_ = _tactical_content(source, objective, need, manager)
    ICTPlanRevision.objects.filter(pk=source.pk).update(state="APPROVED")
    tactical_plan.current_revision = source
    tactical_plan.save()
    replacement = create_plan_revision(strategic_plan, manager)
    if missing_macro:
        PlanningAction.objects.filter(plan_revision=replacement).update(predecessor_action=None)
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(state="SUPERSEDED")
    ICTPlanRevision.objects.filter(pk=replacement.pk).update(state="APPROVED")
    replacement.refresh_from_db()
    strategic_plan.current_revision = replacement
    strategic_plan.save()
    _retarget_dependent_tactical(replacement, manager)
    tactical_plan.refresh_from_db()
    # It stays in force while the new strategy holds its macro-action; without it, it leaves force.
    assert tactical_plan.current_revision_id == (None if missing_macro else source.pk)

    client.force_login(manager)
    form = client.get(reverse("management:planning-plan-revision-create", args=[tactical_plan.pk])).context[
        "form"
    ]
    assert form.instance.predecessor_id == source.pk
    assert form.initial["start_date"] == source.start_date
    assert form.initial["end_date"] == source.end_date
    assert form.initial["strategic_plan_revision"] == replacement
    api = APIClient()
    api.force_authenticate(manager)
    result = api.post(
        reverse("ictplan-revise", args=[tactical_plan.pk]), {"semver": "0.1.0-alpha.2"}, format="json"
    )
    if missing_macro:
        # The owner is asked to review the plan taken out of force.
        from core.models import Notification

        review_request = Notification.objects.get(
            dedup_key=f"planning-tactical-invalidated:{tactical_plan.pk}:{replacement.pk}"
        )
        assert review_request.recipient == cycle.owner and review_request.read_at is None
        assert review_request.about == f"governance.ictplan:{tactical_plan.pk}"
        assert result.status_code == 400, result.data
        assert "strategic_action" in result.data["error"]["detail"]
        assert not tactical_plan.revisions.filter(state="DRAFT").exists()
        assert tactical_plan.revisions.count() == 1
        return
    assert result.status_code == 201, result.data
    revised = ICTPlanRevision.objects.get(pk=result.data["id"])
    assert revised.predecessor_id == source.pk
    assert revised.strategic_plan_revision_id == replacement.pk
    assert (revised.start_date, revised.end_date, revised.next_review) == (
        source.start_date,
        source.end_date,
        source.next_review,
    )
    assert (revised.presentation, revised.introduction) == (source.presentation, source.introduction)
    cloned_action = revised.planningactions.get()
    assert cloned_action.predecessor_action_id == action.pk
    assert cloned_action.strategic_action.plan_revision_id == replacement.pk
    assert cloned_action.strategic_objective.plan_revision_id == replacement.pk
    assert list(cloned_action.goal.indicator_commitments.values_list("plan_revision_id", flat=True)) == [
        revised.pk
    ]
    assert list(cloned_action.needs.all()) == [need]
    source.refresh_from_db()
    # In force until its successor is approved, still following the strategy it was approved under.
    assert source.state == "APPROVED"
    assert source.strategic_plan_revision_id == strategy.pk
    action.refresh_from_db()
    assert action.strategic_action.plan_revision_id == strategy.pk


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("/manage/governance/strategy/?tab=plan#details", "/manage/management/strategy/?tab=plan#details"),
        ("/manage/governance/planning/", "/manage/management/strategy/"),
        ("/manage/governance/planning/cycles/abc/", "/manage/management/planning/cycles/abc/"),
        (
            "/manage/governance/planning/ict-objectives/abc/",
            "/manage/management/strategy/ict-objectives/abc/",
        ),
        (
            "https://example.org/manage/governance/strategy/",
            "https://example.org/manage/governance/strategy/",
        ),
        ("//example.org/manage/governance/strategy/", "//example.org/manage/governance/strategy/"),
    ],
)
def test_strategy_cutover_preserves_immutable_evidence_and_link_context(source, target):
    import hashlib

    from compliance.models import EvidenceArtifact, EvidenceKind

    digest = hashlib.sha256(source.encode()).hexdigest()
    artifact = EvidenceArtifact(kind=EvidenceKind.LINK, url=source, sha256=digest)
    artifact._prefetched_objects_cache = {"collectedexecutionevidence_set": []}
    assert artifact.access_url == target
    assert (without_analysis(artifact.url), artifact.sha256) == (source, digest)


@pytest.mark.parametrize("disable_governance", [False, True])
def test_management_overview_includes_both_planning_horizons(
    client, separate_case, monkeypatch, disable_governance
):
    from core.models import ModuleConfiguration
    from governance.services import dashboard

    manager, cycle, _ = separate_case
    strategy = strategy_for(separate_case)
    plan = _tactical_plan(cycle)
    tactical = create_plan_revision(plan, manager, presentation="Annual", introduction="Delivery")
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
    plan.current_revision = tactical
    plan.save()
    # Exercise section aggregation independently of the PDCA workflow's own tests.
    monkeypatch.setattr(
        dashboard,
        "governance_attention",
        lambda *args, **kwargs: [
            {"revision": revision, "pending": 1, "expired": 0, "improvements": 0, "due_date": None}
            for revision in (strategy, tactical)
        ],
    )
    if disable_governance:
        ModuleConfiguration.objects.create(disabled_keys=["section-governance"])
    client.force_login(manager)
    response = client.get(institutional_url(reverse("management:management-overview")))
    assert response.status_code == 200
    metrics = {item["label"]: item for item in response.context["planning_overview"]}
    assert metrics["Approved plans"]["value"] == 2
    assert (
        metrics["Demands awaiting triage"]["url"]
        == reverse("management:planning-value-list", args=["needs"]) + "?triage=PENDING"
    )
    assert metrics["Pending authorizations"]["value"] == 2
    # Counts at zero that would flag attention join the "Nothing pending" line; a raised one keeps its figure.
    assert {"Overdue planning regularizations", "Open improvements"} <= {
        item["label"] for item in response.context["planning_clear"]
    }
    assert not metrics["Pending authorizations"]["nothing_pending"]
    expected_links = {reverse("management:planning-pdca", args=[r.pk]) for r in (strategy, tactical)}
    assert {
        item["url"] for item in response.context["priorities"] if item["domain_key"] == "pdca"
    } == expected_links
    body = without_analysis_html(response.content.decode())
    assert 'id="planning-overview-title"' in body
    assert 'id="objectives-chart-title"' in body
    assert 'id="indicators-chart-title"' in body
    assert "IT planning" in body
    assert all(link in body for link in expected_links)
    listing = client.get(institutional_url(metrics["Approved plans"]["url"]))
    plans = [plan for cycle in listing.context["cycles"] for plan in cycle.plan_rows]
    assert {p.kind for p in plans} == {"STRATEGIC", "TACTICAL"}
    for item in plans:
        assert client.get(institutional_url(item.workspace_url)).status_code == 200
    governance = client.get(institutional_url(reverse("management:governance-overview")))
    if disable_governance:
        assert governance.status_code == 403
    else:
        assert governance.status_code == 200
        assert governance.context["planning_overview"] == []
        assert not any(item["domain_key"] == "pdca" for item in governance.context["priorities"])
        assert 'id="planning-overview-title"' not in without_analysis_html(governance.content.decode())
        assert 'id="objectives-chart-title"' not in without_analysis_html(governance.content.decode())


def test_cycle_list_keeps_organization_cycles_and_follows_the_selected_unit(
    client, separate_case, unit, other_unit
):
    manager, cycle, _ = separate_case
    assert cycle.scope == "INSTITUTIONAL"
    own = _tactical_plan(cycle, unit)
    other = _tactical_plan(cycle, other_unit)
    client.force_login(manager)
    response = client.get(reverse("management:planning-list"))
    [row] = response.context["cycles"]
    assert {own.pk, other.pk} <= {plan.pk for plan in row.plan_rows}
    body = without_analysis_html(response.content.decode())
    assert "Organization-wide" in body
    assert "Institutional context" not in body
    scoped = client.get(
        reverse("management:planning-list"), {"scope_unit": str(unit.pk), "scope_mode": "own"}
    )
    [row] = scoped.context["cycles"]
    shown = {(plan.kind, plan.unit_id) for plan in row.plan_rows}
    assert {("STRATEGIC", None), ("TACTICAL", unit.pk)} <= shown
    assert ("TACTICAL", other_unit.pk) not in shown


def test_list_shows_and_filters_the_version_in_force_beside_its_draft(client, separate_case):
    manager, cycle, _ = separate_case
    approved = strategy_for(separate_case)
    draft = create_plan_revision(approved.plan, manager, presentation="Next", introduction="Direction")
    assert draft.state == "DRAFT"
    client.force_login(manager)
    for state in ("APPROVED", "DRAFT"):
        result = client.get(reverse("management:planning-list"), {"state": state})
        plans = [plan for cycle in result.context["cycles"] for plan in cycle.plan_rows]
        strategy = next(plan for plan in plans if plan.kind == "STRATEGIC")
        assert f"revision={approved.pk}" in strategy.current_url
        assert f"revision={draft.pk}" in strategy.working_url
    page = result.content.decode()
    assert f"In force: approved · Revision {approved.revision}" in page
    assert f"In preparation: draft · Revision {draft.revision}" in page


def test_a_demand_covered_only_by_the_strategy_asks_to_detail_its_solution(separate_case):
    from governance.models import PlanningDemand, PlanningSolution
    from governance.services.planning_value import demand_next_action
    from governance.services.planning_workspace import cycle_url
    from tests.support.planning import _strategic_content, _tactical_content
    from tests.support.planning_value import demand as new_demand

    manager, cycle, foundation = separate_case
    need = foundation.need_campaign.needs.get()
    item = new_demand(manager, need.unit, title="Covered by the strategy")
    type(need).objects.filter(pk=need.pk).update(inventory_item=item)
    PlanningDemand.objects.filter(pk=item.pk).update(state="PLANNED")
    item.refresh_from_db()
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    strategy = create_plan_revision(
        strategic_plan,
        manager,
        start_date=date(2026, 1, 1),
        presentation="Strategy",
        introduction="Direction",
    )
    objective, _ = _strategic_content(strategy, manager)
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(state="APPROVED")
    strategic_plan.current_revision = strategy
    strategic_plan.save()
    solution = PlanningSolution.objects.get(plan_revision=strategy)
    tactical_plan = _tactical_plan(cycle)
    # Only the strategy covers it: detail its solution in the tactical plan, from the plan's card while no
    # tactical draft follows the strategy, then from the solution page (R14-PLAN-02).
    step = demand_next_action(item, [], actor=manager)
    assert step["action"] == f"Detail solution {solution.code} in the tactical plan"
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")
    assert step["action_url"] == cycle_url(cycle, "overview", plan=tactical_plan)
    tactical = create_plan_revision(tactical_plan, manager, presentation="Annual", introduction="Delivery")
    assert demand_next_action(item, [], actor=manager)["action_url"] == reverse(
        "management:planning-value-detail", args=["solutions", solution.pk]
    )
    # Detailed there, the draft is what remains to finish and submit.
    from governance.services.planning_solutions import derive_from_strategic

    derive_from_strategic(manager, solution, tactical)
    step = demand_next_action(item, [], actor=manager)
    assert step["action"] == (
        f"Finish tactical revision {tactical.revision} of {tactical_plan.code} and submit it for deliberation"
    )
    assert step["action_url"] == cycle_url(cycle, "overview", revision=tactical)
    # Submitted, its deliberation is what remains (R15-PLAN-02).
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPRAISAL")
    assert demand_next_action(item, [], actor=manager)["action"] == (
        f"Deliberate tactical revision {tactical.revision} of {tactical_plan.code}"
    )
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="DRAFT")
    # A tactical action in force covers it: a project comes next.
    action, *_ = _tactical_content(tactical, objective, need, manager)
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
    tactical_plan.current_revision = tactical
    tactical_plan.save()
    assert (
        demand_next_action(item, [], actor=manager)["action"]
        == f"Create or link a project for action {action.code}"
    )
    # A restricted action in force covers it too: no detailing is asked, and none is named.
    type(action).objects.filter(plan_revision=tactical).update(visibility="RESTRICTED")
    assert demand_next_action(item, [], actor=manager)["action"] == (
        "Deliver the plan actions; then verify the outcome"
    )


def _covered_demand(separate_case):
    """A demand only the in-force strategy covers, with its selected solution (as above)."""
    from governance.models import PlanningDemand, PlanningSolution
    from tests.support.planning import _strategic_content
    from tests.support.planning_value import demand as make_demand

    manager, cycle, foundation = separate_case
    need = foundation.need_campaign.needs.get()
    item = make_demand(manager, need.unit, title="Covered by the strategy")
    type(need).objects.filter(pk=need.pk).update(inventory_item=item)
    PlanningDemand.objects.filter(pk=item.pk).update(state="PLANNED")
    item.refresh_from_db()
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    strategy = create_plan_revision(
        strategic_plan,
        manager,
        start_date=date(2026, 1, 1),
        presentation="Strategy",
        introduction="Direction",
    )
    _strategic_content(strategy, manager)
    ICTPlanRevision.objects.filter(pk=strategy.pk).update(state="APPROVED")
    strategic_plan.current_revision = strategy
    strategic_plan.save()
    return manager, cycle, item, PlanningSolution.objects.get(plan_revision=strategy)


def test_a_tactical_revision_in_review_is_what_the_demand_awaits(separate_case):
    from core.forms import person_label
    from governance.services.planning_solutions import derive_from_strategic
    from governance.services.planning_value import demand_next_action

    manager, cycle, item, solution = _covered_demand(separate_case)
    tactical_plan = _tactical_plan(cycle)
    tactical = create_plan_revision(tactical_plan, manager, presentation="Annual", introduction="Delivery")
    derive_from_strategic(manager, solution, tactical)

    # In the final review its deliberation is what remains, led there and named by its recorder
    # (R15-PLAN-02).
    recorder = cycle.appraisal_body.chair
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="REVIEW", decision_recorder=recorder)
    step = demand_next_action(item, [], actor=manager)
    assert step["action"] == (f"Deliberate tactical revision {tactical.revision} of {tactical_plan.code}")
    assert step["responsible"] == person_label(recorder)
    assert step["action_url"] == cycle_url(cycle, "plan", revision=tactical, section="approvals")
    # A legacy revision without a recorder names the coordination instead.
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(decision_recorder=None)
    step = demand_next_action(item, [], actor=manager)
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")


def test_with_several_tactical_plans_the_one_in_deliberation_leads(separate_case, unit, other_unit):
    from governance.services.planning_solutions import derive_from_strategic
    from governance.services.planning_value import demand_next_action

    manager, cycle, item, solution = _covered_demand(separate_case)
    # A draft of a lower-coded plan must not hide the revision already in deliberation (R16-PLAN-01).
    low = create_tactical_plan(manager, cycle, f"{cycle.code}-TACT-A", "Tactical A", cycle.final_body, unit)
    high = create_tactical_plan(
        manager, cycle, f"{cycle.code}-TACT-Z", "Tactical Z", cycle.final_body, other_unit
    )
    low_revision = create_plan_revision(low, manager, presentation="Annual", introduction="Delivery")
    high_revision = create_plan_revision(high, manager, presentation="Annual", introduction="Delivery")
    derive_from_strategic(manager, solution, low_revision)
    derive_from_strategic(manager, solution, high_revision)
    ICTPlanRevision.objects.filter(pk=high_revision.pk).update(
        state="APPRAISAL", decision_recorder=cycle.appraisal_body.chair
    )

    step = demand_next_action(item, [], actor=manager)

    assert step["action"] == (f"Deliberate tactical revision {high_revision.revision} of {high.code}")
    assert step["action_url"] == cycle_url(cycle, "plan", revision=high_revision, section="approvals")
