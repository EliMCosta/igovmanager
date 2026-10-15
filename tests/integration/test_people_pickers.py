import pytest

from core.models import AccessRole, Capability, Role, RoleAssignment, UserIdentity
from governance import models as m
from governance.forms import (
    ChangeAssessmentForm,
    ContinuityExerciseForm,
    ContinuityPlanForm,
    ContractObligationForm,
    PerformanceIndicatorForm,
)
from governance.pdca_views import ImprovementForm
from work.forms import ProjectForm

pytestmark = pytest.mark.django_db
pytest_plugins = ["tests.support.contracts"]


def _improvement(instance=None):
    action = m.PlanningAction()
    return ImprovementForm(
        instance=instance or m.PlanningImprovement(review=m.PlanningManagementReview(action=action))
    )


# (form factory, field, role that owns/leads the record)
PICKERS = {
    "improvement": (lambda: _improvement(), "owner", Role.EDITOR),
    "project": (lambda: ProjectForm(), "manager", Role.PROJECT_MANAGER),
    "indicator": (lambda: PerformanceIndicatorForm(), "owner", Role.GOVERNANCE_MANAGER),
    "continuity": (lambda: ContinuityPlanForm(), "owner", Role.GOVERNANCE_MANAGER),
    "exercise": (lambda: ContinuityExerciseForm(plan=m.ContinuityPlan()), "led_by", Role.GOVERNANCE_MANAGER),
    "change": (lambda: ChangeAssessmentForm(), "owner", Role.GOVERNANCE_MANAGER),
    "requester": (lambda: ChangeAssessmentForm(), "requester", Role.GOVERNANCE_MANAGER),
}


@pytest.mark.parametrize("picker", PICKERS)
def test_pickers_offer_people_who_act_not_technical_accounts_readers_or_auditors(user_factory, picker):
    make_form, field, role = PICKERS[picker]
    owner = user_factory(role=role)
    bot = user_factory(role=role)
    UserIdentity.objects.filter(user=bot).update(technical_account=True)
    reader, auditor = user_factory(role=Role.VIEWER), user_factory(role=Role.AUDITOR)
    form = make_form()
    offered = set(form.fields[field].queryset)
    assert owner in offered
    assert not {bot, reader, auditor} & offered
    assert form.fields[field].label_from_instance(owner).startswith(owner.get_full_name() or owner.username)


def test_an_edited_record_keeps_its_current_reader_owner_selectable(user_factory):
    reader = user_factory(role=Role.VIEWER)
    form = PerformanceIndicatorForm(instance=m.PerformanceIndicator(owner=reader))
    assert reader in form.fields["owner"].queryset
    form = _improvement(
        m.PlanningImprovement(owner=reader, review=m.PlanningManagementReview(action=m.PlanningAction()))
    )
    assert reader in form.fields["owner"].queryset


def test_exercise_lead_can_record_the_result_in_the_plan_unit(user_factory, unit, other_unit):
    lead = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    elsewhere = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    updater = user_factory(unit=unit)
    role = AccessRole.objects.create(code="CONTINUITY-UPDATE", name="Continuity editor")
    role.capabilities.set(
        Capability.objects.filter(code__in=["governance.continuity.read", "governance.continuity.update"])
    )
    RoleAssignment.objects.create(user=updater, role=role, unit=unit)
    offered = set(ContinuityExerciseForm(plan=m.ContinuityPlan(unit=unit)).fields["led_by"].queryset)
    assert lead in offered
    assert not {elsewhere, updater} & offered


def test_obligation_owner_is_someone_who_can_update_it_in_the_contract_unit(
    user_factory, contract, other_unit
):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    elsewhere = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    reader, auditor = user_factory(role=Role.VIEWER), user_factory(role=Role.AUDITOR)
    form = ContractObligationForm(instance=m.ContractObligation(contract=contract))
    offered = set(form.fields["owner"].queryset)
    assert manager in offered
    assert not {elsewhere, reader, auditor} & offered
    # An existing obligation keeps its current owner selectable.
    assert (
        reader
        in ContractObligationForm(instance=m.ContractObligation(contract=contract, owner=reader))
        .fields["owner"]
        .queryset
    )


def test_obligation_owner_rule_holds_outside_the_form_too(user_factory, contract, other_unit):
    from django.core.exceptions import ValidationError

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    elsewhere = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    obligation = m.ContractObligation(contract=contract, title="Report", description="Monthly", owner=manager)
    obligation.full_clean()
    obligation.save()
    # The API runs the same model validation, so it cannot hand the obligation to a reader or another unit.
    for person in (user_factory(role=Role.VIEWER), user_factory(role=Role.AUDITOR), elsewhere):
        obligation.owner = person
        with pytest.raises(ValidationError, match="update contract inspection"):
            obligation.full_clean()
    # An owner who lost the permission later does not block other edits.
    m.ContractObligation.objects.filter(pk=obligation.pk).update(owner=elsewhere)
    obligation.refresh_from_db()
    obligation.notes = "Edited"
    obligation.full_clean()
