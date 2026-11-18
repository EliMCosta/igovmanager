import pytest

from core.holders import holder_users, holds, resolve_position, user_holders
from core.models import Holder, JobPosition, JobPositionKind, OrganizationUnit, Position, Role, RoleAssignment
from core.positions import save_position

pytestmark = pytest.mark.django_db


@pytest.fixture
def career():
    return JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI", name="IT Analyst")


def test_a_vacant_seat_falls_to_the_deputy_then_the_heads_up_the_line(unit, user_factory, career):
    child = OrganizationUnit.objects.create(code="SUB", name="Sub", parent=unit)
    boss, deputy, head, staff = (user_factory(role=None) for _ in range(4))
    top = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=boss))
    chief = save_position(Position(unit=child, career_position=career, leadership="HEAD", occupant=head))
    second = save_position(Position(unit=child, career_position=career, leadership="DEPUTY", occupant=deputy))
    seat = save_position(Position(unit=child, career_position=career, occupant=staff))

    assert resolve_position(seat) == staff.pk
    seat.occupant = None
    save_position(seat)
    assert resolve_position(seat) == head.pk  # a plain seat: the unit head first
    chief.occupant = None
    save_position(chief)
    assert resolve_position(chief) == deputy.pk  # a head: the deputy
    second.occupant = None
    save_position(second)
    assert resolve_position(chief) == boss.pk  # then the unit above
    top.occupant = None
    save_position(top)
    assert resolve_position(chief) is None


def test_control_follows_the_deputy_during_leave_and_returns_to_the_head(unit, user_factory, career):
    from core.holders import assign, holder_for
    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance_campaigns import running_campaign

    _, _, assessment = running_campaign(make_catalog.__wrapped__(user_factory), user_factory, unit)
    head = assessment.executor
    deputy = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    seat = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=head))
    save_position(Position(unit=unit, career_position=career, leadership="DEPUTY", occupant=deputy))
    holder = holder_for(position=seat)
    assign(assessment, "executor", holder=holder)
    assessment.save(update_fields=["executor", "executor_holder"])
    for absent, effective in [(True, deputy), (False, head)]:
        seat.temporarily_absent = absent
        save_position(seat)
        assessment.refresh_from_db()
        assert seat.occupant_id == head.pk
        assert assessment.executor_holder_id == holder.pk
        assert assessment.executor_id == effective.pk


def test_control_form_assigns_execution_and_review_to_heads_with_eligible_acting_users(
    unit, other_unit, user_factory, career
):
    from compliance.forms import ProgramControlForm
    from compliance.models import ComplianceProgram
    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance import configured_baseline

    release, control, _ = make_catalog.__wrapped__(user_factory)()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    chief = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=executor))
    second_chief = save_position(Position(unit=other_unit, career_position=career, leadership="HEAD"))
    save_position(Position(unit=other_unit, career_position=career, leadership="DEPUTY", occupant=reviewer))
    program = ComplianceProgram.objects.create(code="HEADS", name="Infrastructure", unit=unit)
    _, item = configured_baseline(program, release, control, manager)
    form = ProgramControlForm(
        {
            "owner": f"position:{chief.pk}",
            "default_reviewer": f"position:{second_chief.pk}",
            "cadence": item.cadence,
            "execution_mode": item.execution_mode,
        },
        instance=item,
    )
    assert form.is_valid(), form.errors
    item = form.save()
    assert (item.owner_id, item.owner_holder.position_id) == (executor.pk, chief.pk)
    assert (item.default_reviewer_id, item.default_reviewer_holder.position_id) == (
        reviewer.pk,
        second_chief.pk,
    )


def test_a_role_holder_is_everyone_with_the_role_in_that_exact_unit(unit, other_unit, user_factory):
    inside = user_factory(role=Role.VIEWER, unit=unit)
    elsewhere = user_factory(role=Role.VIEWER, unit=other_unit)
    holder = Holder.objects.create(role_id=Role.VIEWER, unit=unit)

    class Item:
        owner = None
        owner_id = None
        owner_holder = holder

    assert holds(inside, Item, "owner") and not holds(elsewhere, Item, "owner")
    assert holder_users(Item, "owner") == [inside]
    assert set(Holder.objects.filter(pk__in=user_holders(inside)).values_list("pk", flat=True)) == {holder.pk}
    RoleAssignment.objects.filter(user=inside).delete()
    assert not holds(inside, Item, "owner")


def test_a_position_owned_process_follows_the_occupant(unit, user_factory, career):
    from governance.models import ITProcess
    from tests.support.it_processes import make_process

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    seat = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=first))
    process = make_process(unit, first, owner_holder=Holder.objects.create(position=seat))

    seat.occupant = second
    save_position(seat)
    assert ITProcess.objects.get(pk=process.pk).owner_id == second.pk


@pytest.mark.parametrize(
    ("visibility", "readers"),
    [
        ("UNIT", {"inside", "manager"}),
        ("TEAM", {"elsewhere", "manager"}),
        ("UNITS", {"elsewhere", "manager"}),
        ("MODULE", {"inside", "elsewhere", "manager"}),
    ],
)
def test_who_reads_a_process_follows_its_visibility(unit, other_unit, user_factory, visibility, readers):
    from core.permissions import authorized_queryset
    from governance.models import ITProcess
    from tests.support.it_processes import make_process

    people = {
        "manager": user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit),
        "inside": user_factory(role=Role.VIEWER, unit=unit),
        "elsewhere": user_factory(role=Role.VIEWER, unit=other_unit),
    }
    process = make_process(unit, people["manager"], visibility=visibility)
    if visibility == "UNITS":
        process.visible_units.set([other_unit])
    if visibility == "TEAM":  # a role in the other unit is on the team
        process.team_holders.set([Holder.objects.create(role_id=Role.VIEWER, unit=other_unit)])

    seen = {
        name
        for name, user in people.items()
        if authorized_queryset(ITProcess.objects.all(), user).filter(pk=process.pk).exists()
    }
    assert seen == readers


def test_a_team_campaign_hides_itself_and_its_assessments_from_the_rest_of_its_unit(user_factory, unit):
    from compliance.permissions import scoped_assessments, scoped_campaigns
    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance_campaigns import running_campaign

    _manager, campaign, assessment = running_campaign(
        make_catalog.__wrapped__(user_factory), user_factory, unit
    )
    reader = user_factory(role=Role.AUDITOR, unit=unit)

    def sees():
        return (
            scoped_campaigns(reader).filter(pk=campaign.pk).exists(),
            scoped_assessments(reader).filter(pk=assessment.pk).exists(),
        )

    assert sees() == (True, True)
    campaign.visibility = "TEAM"
    campaign.save(update_fields=["visibility"])
    assert sees() == (False, False)
    campaign.team_users.add(reader)
    assert sees() == (True, True)


def test_a_team_campaign_hides_its_action_evidence_and_reports_but_not_from_its_finding_owner(
    user_factory, unit
):
    from datetime import timedelta

    from django.utils import timezone

    from compliance.models import ComplianceFinding, ComplianceReport, EvidenceArtifact, FindingAction
    from compliance.permissions import scoped_campaigns, scoped_evidence
    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance_campaigns import running_campaign

    manager, campaign, assessment = running_campaign(
        make_catalog.__wrapped__(user_factory), user_factory, unit
    )
    owner = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    reader = user_factory(role=Role.AUDITOR, unit=unit)
    due = timezone.localdate() + timedelta(days=5)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=assessment, title="F", description="F", remediation_due_date=due
    )
    action = FindingAction.objects.create(
        finding=finding, title="A", description="A", owner=owner, due_date=due
    )
    evidence = EvidenceArtifact.objects.create(
        program=campaign.program,
        finding_action=action,
        kind="LINK",
        title="E",
        url="https://example.org",
        uploaded_by=owner,
    )
    ComplianceReport.objects.create(
        program=campaign.program, campaign=campaign, format="CSV", requested_by=manager
    )
    campaign.visibility = "TEAM"
    campaign.save(update_fields=["visibility"])

    assert not scoped_evidence(reader).filter(pk=evidence.pk).exists()
    assert scoped_campaigns(owner).filter(pk=campaign.pk).exists()  # who answers for an action reads it

    from rest_framework.test import APIClient

    api = APIClient()
    api.force_authenticate(reader)
    listed = api.get("/api/v1/management/compliance/reports/")
    assert listed.status_code == 200 and listed.json()["count"] == 0


def test_a_role_must_grant_what_it_is_assigned_and_cannot_review_what_it_owns(user_factory, unit):
    from django.core.exceptions import ValidationError

    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance_campaigns import running_campaign

    _manager, _campaign, assessment = running_campaign(
        make_catalog.__wrapped__(user_factory), user_factory, unit
    )
    user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    control = assessment.program_control
    control.owner, control.owner_holder = None, Holder.objects.create(role_id=Role.VIEWER, unit=unit)
    with pytest.raises(ValidationError) as refused:
        control.full_clean()
    assert "owner" in refused.value.message_dict

    managers = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    control.owner_holder = control.default_reviewer_holder = managers
    control.default_reviewer = None
    with pytest.raises(ValidationError) as refused:
        control.full_clean()
    assert refused.value.message_dict["default_reviewer"] == ["The reviewer cannot run a campaign control."]


def test_a_control_test_can_be_created_for_a_role_through_the_api(user_factory, unit):
    from rest_framework.test import APIClient

    from compliance.models import ControlTest
    from tests.support.compliance import catalog_factory as make_catalog
    from tests.support.compliance_campaigns import running_campaign

    manager, _campaign, assessment = running_campaign(
        make_catalog.__wrapped__(user_factory), user_factory, unit
    )
    user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    api = APIClient()
    api.force_authenticate(manager)
    response = api.post(
        "/api/v1/management/compliance/tests/",
        {
            "program_control": str(assessment.program_control_id),
            "name": "Role test",
            "objective": "O",
            "procedure": "P",
            "expected_result": "R",
            "default_executor_holder": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}",
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    created = ControlTest.objects.get(pk=response.json()["id"])
    assert (
        created.default_executor_id is None
        and created.default_executor_holder.role_id == Role.COMPLIANCE_MANAGER
    )
