import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from core.models import CapabilityCode, Role, UserIdentity
from core.review import reviewer_queryset
from governance.forms import GovernanceBodyForm, GovernanceRiskForm
from governance.models import GovernanceBody
from governance.services.risk_planning import planning_managers
from tests.support.risk_governance import create_risk

pytestmark = pytest.mark.django_db

ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)


def _flag(user, value=True):
    UserIdentity.objects.update_or_create(user=user, defaults={"technical_account": value})


def test_flagged_account_is_not_a_reviewer_but_unflagged_and_row_less_users_are(user_factory):
    bot = user_factory(role=Role.GOVERNANCE_MANAGER)
    plain = user_factory(role=Role.GOVERNANCE_MANAGER)
    rowless = user_factory(role=Role.GOVERNANCE_MANAGER)
    _flag(bot)
    UserIdentity.objects.filter(user=rowless).delete()
    assert set(reviewer_queryset(roles=ROLES)) == {plain, rowless}
    assert bot in reviewer_queryset(roles=ROLES, people_only=False)


def test_flagged_account_is_not_asked_for_planning_coverage(planning_case, user_factory):
    manager, _, _, _, need, _, _ = planning_case
    reader = user_factory(unit=need.unit)
    assert manager in planning_managers(reader, need.unit_id)
    _flag(manager)
    assert manager not in planning_managers(reader, need.unit_id)


def test_picker_drops_a_flagged_account_but_keeps_the_record_current_value(unit, user_factory):
    owner, bot = user_factory(role=Role.GOVERNANCE_MANAGER), user_factory(role=Role.GOVERNANCE_MANAGER)
    _flag(bot)
    assert bot not in GovernanceRiskForm().fields["owner"].queryset
    assert owner in GovernanceRiskForm().fields["owner"].queryset
    risk = create_risk(unit, bot)
    assert bot in GovernanceRiskForm(instance=risk).fields["owner"].queryset


def test_body_edit_keeps_a_flagged_member_but_does_not_offer_other_flagged_accounts(unit, user_factory):
    person, bot, other_bot = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(3))
    _flag(bot)
    _flag(other_bot)
    body = GovernanceBody.objects.create(
        code="CGOV-BOT", name="Committee", mandate="Decide.", unit=unit, chair=person
    )
    body.members.add(person, bot)
    data = {
        "code": body.code,
        "name": "Renamed committee",
        "mandate": body.mandate,
        "unit": unit.pk,
        "chair": person.pk,
        "members": [person.pk, bot.pk],
    }
    form = GovernanceBodyForm(data, instance=body)
    assert other_bot not in form.fields["members"].queryset
    assert form.is_valid(), form.errors
    form.save()
    assert set(body.members.all()) == {person, bot}


def test_settings_form_toggles_the_technical_account_flag(client, user_factory):
    from tests.support.work import grant_work_management

    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    target = user_factory(role=Role.VIEWER)
    UserIdentity.objects.filter(user=target).delete()
    client.force_login(admin)
    url = reverse("management:responsible-edit", args=[target.pk])
    data = {"username": target.username, "first_name": "", "last_name": "", "email": "", "is_active": "on"}

    assert client.post(url, {**data, "technical_account": "on"}).status_code == 302
    assert get_user_model().objects.get(pk=target.pk).identity_metadata.technical_account
    assert client.post(url, data).status_code == 302
    assert not get_user_model().objects.get(pk=target.pk).identity_metadata.technical_account


@pytest.mark.parametrize("flag", [True, False])
def test_settings_form_shows_the_flag(client, user_factory, flag):
    from tests.support.work import grant_work_management

    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    target = user_factory(role=Role.VIEWER)
    _flag(target, flag)
    client.force_login(admin)
    form = client.get(reverse("management:responsible-edit", args=[target.pk])).context["form"]
    assert form["technical_account"].value() is flag


def test_flagged_planning_manager_still_gets_the_triage_task_opened_and_closed_with_the_demand(
    planning_case, user_factory, django_capture_on_commit_callbacks
):
    from governance import models as m
    from governance.services import planning_assurance
    from work.models import TERMINAL_TASK_STATUSES, Task
    from work.permissions import eligible_users

    manager, *_, need, _, _ = planning_case
    # Every planning manager of the unit is a technical account: only the capability rule gives them the task.
    for account in eligible_users({need.unit_id}, capability=CapabilityCode.PLANNING_MANAGE, action="update"):
        _flag(account)
    with django_capture_on_commit_callbacks(execute=True):
        item = m.PlanningDemand.objects.create(
            unit=need.unit,
            owner=user_factory(role=None),
            requester=user_factory(role=None),
            title="Untriaged demand",
            category=need.category,
            description="Slow service",
            justification="Citizen access",
            expected_outcome="Faster service",
        )
    tasks = Task.objects.filter(source_key__endswith=f"planning-demand-triage:{item.pk}")
    assert tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
    with django_capture_on_commit_callbacks(execute=True):
        planning_assurance.triage(manager, item, "DEFERRED", "Next budget year")
    assert not tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
