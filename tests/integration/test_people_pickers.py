import pytest

from core.models import Role, UserIdentity
from governance import models as m
from governance.forms import (
    ChangeAssessmentForm,
    ContinuityExerciseForm,
    ContinuityPlanForm,
    PerformanceIndicatorForm,
)
from governance.pdca_views import ImprovementForm
from work.forms import ProjectForm

pytestmark = pytest.mark.django_db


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
    "exercise": (lambda: ContinuityExerciseForm(), "led_by", Role.GOVERNANCE_MANAGER),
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
