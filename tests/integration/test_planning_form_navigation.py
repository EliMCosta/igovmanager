from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

import pytest
from django.forms.models import model_to_dict
from django.urls import reverse

from core.models import ModuleConfiguration, Role, RoleAssignment
from governance.models import ICTPlanRevision, PlanningCycle, PlanningTemplate
from governance.services.planning import configure_plan_organization
from tests.support.client import without_analysis
from tests.support.planning import _approved_foundation, _cycle, _revision, _tactical_plan

pytestmark = pytest.mark.django_db


@pytest.fixture
def navigation_case(client, user_factory):
    manager = user_factory(superuser=True)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    client.force_login(manager)
    return manager, approver, cycle


def form_url(cycle, target, **context):
    route, pk = (
        ("planning-cycle-edit", cycle.pk) if target == "cycle" else ("planning-profile", cycle.template_id)
    )
    return reverse("management:" + route, args=[pk]) + "?" + urlencode(context)


def payload(form):
    return {
        name: "" if value is None else value
        for name, value in model_to_dict(form.instance, fields=form._meta.fields).items()
    }


@pytest.mark.parametrize("perspective", ["", "strategy", "tactical", "unknown"])
def test_new_cycle_stays_in_the_entry_area(client, navigation_case, unit, perspective):
    _, _, cycle = navigation_case
    area = "tactical" if perspective == "tactical" else "strategy"
    list_url = reverse(
        "management:planning-tactical-list" if area == "tactical" else "management:planning-list"
    )
    url = reverse("management:planning-cycle-create") + "?" + urlencode({"perspective": perspective})
    page = client.get(url)
    assert page.status_code == 200
    assert page.context["cancel_url"] == list_url
    invalid = client.post(url, {"title": ""})
    assert invalid.status_code == 200
    assert invalid.context["form"].errors
    assert invalid.context["cancel_url"] == list_url
    data = payload(client.get(reverse("management:planning-cycle-edit", args=[cycle.pk])).context["form"])
    selected = {"scope": "SELECTED_UNITS", "covered_units": [unit.pk]}
    saved = client.post(url, data | selected | {"code": "NEW-NAV", "title": "New cycle"})
    assert saved.status_code == 302
    created = PlanningCycle.objects.get(code="NEW-NAV")
    assert set(created.plans.values_list("kind", "unit")) == {("STRATEGIC", None), ("TACTICAL", unit.pk)}
    plan = created.plans.get(kind="TACTICAL" if area == "tactical" else "STRATEGIC")
    assert urlsplit(without_analysis(saved.url)).path == reverse(
        f"management:planning-{area}-detail", args=[plan.pk]
    )
    opened = client.get(saved.url)
    assert opened.status_code == 200
    assert opened.context["focused_plan"] == plan


@pytest.mark.parametrize("target", ["cycle", "profile"])
@pytest.mark.parametrize(
    ("kind", "requested", "expected"),
    [
        ("STRATEGIC", "tactical", "strategy"),
        ("TACTICAL", "strategy", "tactical"),
        ("CONSOLIDATED", "strategy", "strategy"),
        ("CONSOLIDATED", "tactical", "tactical"),
    ],
)
def test_form_save_cancel_and_errors_keep_selected_plan(
    client, navigation_case, target, kind, requested, expected
):
    manager, _, cycle = navigation_case
    if kind == "CONSOLIDATED":
        cycle = configure_plan_organization(cycle, manager, "CONSOLIDATED")
    plan = _tactical_plan(cycle) if kind == "TACTICAL" else cycle.plans.get(kind=kind)
    url = form_url(cycle, target, plan=plan.pk, perspective=requested, q="retained", year="2026")
    page = client.get(url)
    assert page.status_code == 200
    return_url = page.context["cancel_url"]
    assert urlsplit(return_url).path == reverse(f"management:planning-{expected}-detail", args=[plan.pk])
    assert parse_qs(urlsplit(return_url).query) == {"tab": ["overview"], "q": ["retained"], "year": ["2026"]}
    assert page.wsgi_request.planning_perspective == expected
    data = payload(page.context["form"])
    invalid = client.post(
        url, data | ({"title": ""} if target == "cycle" else {"minimum_tactical_months": "bad"})
    )
    assert invalid.status_code == 200
    assert invalid.context["form"].errors
    assert invalid.context["cancel_url"] == return_url
    saved = client.post(url, data)
    assert saved.status_code == 302
    assert without_analysis(saved.url) == return_url
    assert client.get(without_analysis(saved.url)).context["focused_plan"] == plan


@pytest.mark.parametrize("target", ["cycle", "profile"])
def test_historical_revision_and_revision_only_context_are_retained(client, navigation_case, unit, target):
    manager, approver, cycle = navigation_case
    cycle = configure_plan_organization(cycle, manager, "CONSOLIDATED")
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get()
    historical = _revision(plan, foundation, manager)
    ICTPlanRevision.objects.filter(pk=historical.pk).update(state="SUPERSEDED")
    historical.refresh_from_db()
    _revision(plan, foundation, manager, predecessor=historical)
    url = form_url(cycle, target, revision=historical.pk, perspective="tactical")
    page = client.get(url)
    assert page.status_code == 200
    destination = page.context["cancel_url"]
    assert parse_qs(urlsplit(destination).query)["revision"] == [str(historical.pk)]
    saved = client.post(url, payload(page.context["form"]))
    assert saved.status_code == 302
    assert without_analysis(saved.url) == destination
    opened = client.get(destination)
    assert opened.status_code == 200
    assert opened.context["revision"].pk == historical.pk
    assert opened.context["perspective"] == "tactical"


@pytest.mark.parametrize("target", ["cycle", "profile"])
@pytest.mark.parametrize("perspective", ["", "tactical"])
def test_context_free_forms_return_to_the_requested_list(client, navigation_case, target, perspective):
    _, _, cycle = navigation_case
    url = form_url(cycle, target, perspective=perspective)
    page = client.get(url)
    expected = reverse("management:planning-tactical-list" if perspective else "management:planning-list")
    assert page.context["cancel_url"] == expected
    assert without_analysis(client.post(url, payload(page.context["form"])).url) == expected


@pytest.mark.parametrize("target", ["cycle", "profile"])
@pytest.mark.parametrize("context", [{"plan": "bad"}, {"revision": "bad"}, {"plan": str(UUID(int=1))}])
def test_invalid_context_is_rejected_before_any_write(client, navigation_case, target, context):
    _, _, cycle = navigation_case
    page = client.get(form_url(cycle, target))
    data = payload(page.context["form"])
    before = model_to_dict(cycle if target == "cycle" else cycle.template)
    data.update(title="Should not be saved", minimum_tactical_months=99)
    url = form_url(cycle, target, **context)
    assert client.get(url).status_code == 404
    assert client.post(url, data).status_code == 404
    obj = cycle if target == "cycle" else cycle.template
    obj.refresh_from_db()
    assert model_to_dict(obj) == before


def test_foreign_cycle_template_and_plan_revision_pairs_are_rejected(client, navigation_case, unit):
    manager, approver, cycle = navigation_case
    other = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="OTHER")
    foundation, _ = _approved_foundation(other, manager, approver, unit)
    revision = _revision(other.plans.get(), foundation, manager)
    plan = cycle.plans.get(kind="STRATEGIC")
    new_template = PlanningTemplate.objects.create(code="OTHER-TEMPLATE", name="Other template")
    original_title = cycle.title
    queries = [
        form_url(cycle, "cycle", plan=revision.plan_id),
        form_url(cycle, "cycle", revision=revision.pk),
        form_url(cycle, "profile", plan=plan.pk, revision=revision.pk),
        reverse("management:planning-profile", args=[new_template.pk]) + "?plan=" + str(plan.pk),
        reverse("management:planning-profile", args=[new_template.pk]) + "?revision=" + str(revision.pk),
        reverse("management:planning-cycle-create") + "?plan=" + str(plan.pk),
    ]
    for url in queries:
        assert client.get(url).status_code == 404
        assert client.post(url, {"title": "Not saved", "minimum_tactical_months": 99}).status_code == 404
    cycle.refresh_from_db()
    new_template.refresh_from_db()
    assert cycle.title == original_title
    assert new_template.minimum_tactical_months is None


def test_profile_context_respects_cycle_scope_and_existing_permissions(
    client, navigation_case, user_factory, other_unit
):
    manager, _, cycle = navigation_case
    outsider = user_factory(superuser=True)
    outsider.set_unusable_password()
    outsider.save(update_fields=["password"])
    RoleAssignment.objects.create(user=outsider, role_id=Role.GOVERNANCE_MANAGER, unit=other_unit)
    PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    plan = cycle.plans.get(kind="STRATEGIC")
    client.force_login(outsider)
    url = form_url(cycle, "profile", plan=plan.pk)
    assert client.get(url).status_code == 404
    assert client.post(url, {"minimum_tactical_months": 99}).status_code == 404
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    assert client.get(form_url(cycle, "profile")).status_code == 403
    client.force_login(manager)
    ModuleConfiguration.objects.create(disabled_keys=["planning-cycles"])
    assert client.get(form_url(cycle, "profile")).status_code == 403
    assert client.post(form_url(cycle, "cycle"), {}).status_code == 403


def test_selected_units_cycle_takes_a_unit_collaborator(client, navigation_case, unit, user_factory):
    _, _, cycle = navigation_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    PlanningCycle.covered_units.through.objects.create(planningcycle=cycle, organizationunit=unit)
    collaborator = user_factory(role=None)
    response = client.post(
        reverse("management:planning-team-member-create", args=[cycle.pk]),
        {
            "user": collaborator.pk,
            "role": "COLLABORATOR",
            "unit": unit.pk,
            "visibility": "INTERNAL",
            "active": "on",
        },
    )
    assert response.status_code == 302, response.content.decode()[:500]
    assert cycle.team_memberships.filter(user=collaborator, unit=unit).exists()


@pytest.mark.parametrize("mode", ["SEPARATE", "CONSOLIDATED"])
def test_switching_plan_organization_returns_to_the_replacement_plan(client, navigation_case, mode):
    manager, _, cycle = navigation_case
    if mode == "CONSOLIDATED":
        cycle = configure_plan_organization(cycle, manager, mode)
    plan = _tactical_plan(cycle) if mode == "SEPARATE" else cycle.plans.get(kind="CONSOLIDATED")
    url = form_url(cycle, "cycle", plan=plan.pk, perspective="tactical")
    page = client.get(url)
    new_mode = "SEPARATE" if mode == "CONSOLIDATED" else "CONSOLIDATED"
    saved = client.post(url, payload(page.context["form"]) | {"plan_organization": new_mode})
    assert saved.status_code == 302
    opened = client.get(saved.url)
    assert opened.status_code == 200
    # An organization-wide cycle starts without tactical plans, so the strategy plan replaces it.
    assert opened.context["perspective"] == ("strategy" if new_mode == "SEPARATE" else "tactical")
    assert opened.context["focused_plan"].pk != plan.pk
    assert opened.context["focused_plan"].kind == ("STRATEGIC" if new_mode == "SEPARATE" else "CONSOLIDATED")
