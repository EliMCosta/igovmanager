from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.forms.models import model_to_dict
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from governance.forms import PlanningCycleForm
from governance.models import PlanningCycle, PlanningTemplate
from governance.services.planning import configure_plan_organization
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _revision as _revision
from work.models import ManagementPortfolio

pytestmark = pytest.mark.django_db


@pytest.fixture
def organization_case(user_factory):
    PlanningTemplate.objects.get_or_create(
        code="STANDARD", defaults={"name": "Standard IT planning", "is_default": True}
    )
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver)
    return manager, approver, cycle


def _payload(cycle):
    values = model_to_dict(cycle, fields=PlanningCycleForm.Meta.fields)
    values["covered_units"] = [str(unit.pk) for unit in cycle.covered_units.all()]
    return values


def test_creation_uses_separate_documents_without_modality(client, organization_case):
    manager, _, cycle = organization_case
    client.force_login(manager)
    url = reverse("management:planning-cycle-create")
    form = client.get(url).context["form"]
    assert "mode" not in form.fields
    assert "plan_organization" not in form.fields
    payload = _payload(cycle) | {"code": "NEW-CYCLE", "title": "New cycle"}
    result = client.post(url, payload)
    assert result.status_code == 302
    created = PlanningCycle.objects.get(code="NEW-CYCLE")
    assert created.mode == "SEPARATE"
    # Organization-wide cycles add their tactical plans per unit later.
    assert set(created.plans.values_list("kind", flat=True)) == {"STRATEGIC"}


def test_settings_switch_empty_plans_and_preserve_separate_on_unrelated_edit(client, organization_case):
    manager, _, cycle = organization_case
    client.force_login(manager)
    url = reverse("management:planning-cycle-edit", args=[cycle.pk])
    form = client.get(url).context["form"]
    assert "mode" not in form.fields
    assert form.initial["plan_organization"] == "CONSOLIDATED"
    result = client.post(url, _payload(cycle) | {"plan_organization": "SEPARATE"})
    assert result.status_code == 302
    cycle.refresh_from_db()
    assert cycle.mode == "SEPARATE"
    plan_ids = set(cycle.plans.values_list("pk", flat=True))
    assert set(cycle.plans.values_list("kind", flat=True)) == {"STRATEGIC"}
    result = client.post(url, _payload(cycle) | {"title": "Updated title"})
    assert result.status_code == 302
    cycle.refresh_from_db()
    assert cycle.mode == "SEPARATE"
    assert set(cycle.plans.values_list("pk", flat=True)) == plan_ids
    configure_plan_organization(cycle, manager, "CONSOLIDATED")
    assert list(cycle.plans.values_list("kind", flat=True)) == ["CONSOLIDATED"]


def test_plan_organization_requires_update_authority(organization_case, user_factory):
    _, _, cycle = organization_case
    with pytest.raises(PermissionDenied):
        configure_plan_organization(cycle, user_factory(), "SEPARATE")
    cycle.refresh_from_db()
    assert cycle.mode == "CONSOLIDATED"


def test_revisions_block_organization_changes_and_keep_history(organization_case, unit):
    manager, approver, cycle = organization_case
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    with pytest.raises(ValidationError):
        configure_plan_organization(cycle, manager, "SEPARATE")
    cycle.refresh_from_db()
    revision.refresh_from_db()
    assert cycle.mode == "CONSOLIDATED"
    assert cycle.plans.get().pk == revision.plan_id
    assert PlanningCycleForm(instance=cycle).fields["plan_organization"].disabled


def test_portfolio_links_block_organization_changes(organization_case):
    manager, _, cycle = organization_case
    plan = cycle.plans.get()
    portfolio = ManagementPortfolio.objects.create(
        code="PORT-ORG",
        title="Portfolio",
        description="Test",
        objective="Test",
        manager=manager,
        created_by=manager,
        planning_plan=plan,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=365),
    )
    with pytest.raises(ValidationError):
        configure_plan_organization(cycle, manager, "SEPARATE")
    cycle.refresh_from_db()
    portfolio.refresh_from_db()
    assert cycle.mode == "CONSOLIDATED"
    assert cycle.plans.get().pk == portfolio.planning_plan_id
    assert PlanningCycleForm(instance=cycle).fields["plan_organization"].disabled


def test_api_configuration_is_atomic_and_preserves_existing_contract(organization_case):
    manager, _, cycle = organization_case
    api = APIClient()
    api.force_authenticate(manager)
    url = reverse("planningcycle-detail", args=[cycle.pk])
    result = api.patch(url, {"mode": "SEPARATE"}, format="json")
    assert result.status_code == 200, result.data
    assert set(cycle.plans.values_list("kind", flat=True)) == {"STRATEGIC"}
    plan_ids = set(cycle.plans.values_list("pk", flat=True))
    result = api.patch(url, {"mode": "CONSOLIDATED", "scope": "SELECTED_UNITS"}, format="json")
    assert result.status_code == 400
    cycle.refresh_from_db()
    assert cycle.mode == "SEPARATE"
    assert set(cycle.plans.values_list("pk", flat=True)) == plan_ids


def test_api_creation_defaults_to_separate_documents(organization_case):
    manager, _, cycle = organization_case
    api = APIClient()
    api.force_authenticate(manager)
    payload = _payload(cycle) | {"code": "API-NEW", "title": "New cycle via API"}
    result = api.post(reverse("planningcycle-list"), payload, format="json")
    assert result.status_code == 201, result.data
    created = PlanningCycle.objects.get(code="API-NEW")
    assert created.mode == "SEPARATE"
    # Organization-wide cycles add their tactical plans per unit later.
    assert set(created.plans.values_list("kind", flat=True)) == {"STRATEGIC"}


@pytest.mark.parametrize("language", ["pt-br", "en", "es"])
def test_plan_codes_do_not_depend_on_interface_language(organization_case, unit, language):
    from django.utils.translation import override

    manager, approver, _ = organization_case
    with override(language):
        cycle = _cycle(
            mode="SEPARATE", manager=manager, approver=approver, unit=unit, suffix=language.upper()
        )
    assert set(cycle.plans.values_list("code", flat=True)) == {
        f"{cycle.code}-STRAT",
        f"{cycle.code}-TACT-{unit.code}",
    }


def test_governance_decision_save_enforces_clean_validation(organization_case, unit, other_unit):
    from governance.models import GovernanceBody, GovernanceDecision

    manager, approver, _ = organization_case
    inactive_body = GovernanceBody.objects.create(
        code="INACTIVE-B8",
        name="Inactive Body",
        mandate="Mandate",
        chair=approver,
        unit=unit,
        active=False,
    )
    with pytest.raises(ValidationError):
        GovernanceDecision(
            reference="DEC-B8-INACTIVE",
            title="Invalid decision",
            decision="Decision text",
            rationale="Rationale",
            unit=unit,
            decision_body=inactive_body,
            owner=manager,
            decided_on=timezone.localdate(),
        ).save()
    foreign_body = GovernanceBody.objects.create(
        code="FOREIGN-B8",
        name="Foreign Body",
        mandate="Mandate",
        chair=approver,
        unit=other_unit,
    )
    with pytest.raises(ValidationError):
        GovernanceDecision(
            reference="DEC-B8-UNIT",
            title="Cross unit decision",
            decision="Decision text",
            rationale="Rationale",
            unit=unit,
            decision_body=foreign_body,
            owner=manager,
            decided_on=timezone.localdate(),
        ).save()
