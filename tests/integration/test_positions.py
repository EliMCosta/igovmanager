import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import (
    AccessRole,
    AssignmentSource,
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    PositionLeadership,
    Role,
    RoleAssignment,
    SegregationRule,
)
from core.positions import save_position
from tests.support.client import refused_post

pytestmark = pytest.mark.django_db


@pytest.fixture
def unit():
    return OrganizationUnit.objects.create(code="STI", name="Technology")


@pytest.fixture
def career():
    return JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI", name="IT Analyst")


def _seat(unit, career, roles=(), **fields):
    return save_position(
        Position(unit=unit, career_position=career, **fields),
        [AccessRole.objects.get(pk=code) for code in roles],
    )


def _position_roles(user):
    return set(
        RoleAssignment.objects.filter(user=user, source=AssignmentSource.POSITION).values_list(
            "role_id", "unit_id"
        )
    )


def test_occupying_and_vacating_syncs_roles_and_head(unit, career, user_factory):
    first, second = user_factory(role=None), user_factory(role=None)
    seat = _seat(unit, career, [Role.EDITOR], leadership=PositionLeadership.HEAD, occupant=first)
    assert _position_roles(first) == {(Role.EDITOR, unit.pk)}
    assert unit.head == first

    seat.occupant = second
    save_position(seat)
    assert _position_roles(first) == set()
    assert _position_roles(second) == {(Role.EDITOR, unit.pk)}

    seat.occupant = None
    save_position(seat)
    assert _position_roles(second) == set()
    assert unit.head is None


def test_existing_local_assignment_is_preserved(unit, career, user_factory):
    user = user_factory(role=Role.EDITOR, unit=unit)
    seat = _seat(unit, career, [Role.EDITOR], occupant=user)
    seat.occupant = None
    save_position(seat)
    assert RoleAssignment.objects.filter(user=user, role=Role.EDITOR, source=AssignmentSource.LOCAL).exists()


def test_segregation_conflict_rolls_back_occupation(unit, career, user_factory):
    user = user_factory(role=Role.AUDITOR)
    SegregationRule.objects.create(
        role_a=AccessRole.objects.get(pk=Role.AUDITOR),
        role_b=AccessRole.objects.get(pk=Role.EDITOR),
        reason="Separate auditing from editing.",
    )
    seat = _seat(unit, career, [Role.EDITOR])
    seat.occupant = user
    with pytest.raises(ValidationError):
        save_position(seat)
    assert Position.objects.get(pk=seat.pk).occupant is None
    assert _position_roles(user) == set()


def test_seat_rules(unit, career, user_factory):
    _seat(unit, career, leadership=PositionLeadership.HEAD)
    with pytest.raises(ValidationError, match="already has a head position"):
        _seat(unit, career, leadership=PositionLeadership.HEAD)
    user = user_factory(role=None)
    _seat(unit, career, occupant=user)
    with pytest.raises(ValidationError):
        _seat(unit, career, occupant=user)
    with pytest.raises(ValidationError):
        _seat(unit, career, [Role.ADMIN])


def test_deactivation_guards(unit, career, user_factory):
    user = user_factory(role=None)
    _seat(unit, career, occupant=user)
    user.is_active = False
    with pytest.raises(ValidationError) as exc:
        user.save()
    assert exc.value.code == "occupied_position"
    unit.active = False
    with pytest.raises(ValidationError):
        unit.save()


def test_position_assignment_is_read_only(client, unit, career, user_factory):
    user = user_factory(role=None)
    _seat(unit, career, [Role.EDITOR], occupant=user)
    assignment = RoleAssignment.objects.get(user=user, source=AssignmentSource.POSITION)
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.get(reverse("management:role-assignment-edit", args=[assignment.pk]))
    assert response.status_code == 403
    assert "Roles granted by a position should be changed on the position." in response.content.decode()
    assert refused_post(client.post(reverse("management:role-assignment-delete", args=[assignment.pk])))
    assert client.delete(f"/api/v1/settings/assignments/{assignment.pk}/").status_code == 403


def test_create_several_vacant_seats_and_list_pages(client, unit, career, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.post(
        reverse("management:position-create", args=[unit.pk]),
        {"career_position": career.pk, "leadership": PositionLeadership.NONE, "quantity": 3, "active": "on"},
    )
    assert response.status_code == 302, response.content.decode()[:2000]
    assert unit.positions.filter(occupant__isnull=True).count() == 3

    page = client.get(reverse("management:unit-positions", args=[unit.pk]))
    assert page.status_code == 200
    assert "IT Analyst" in page.content.decode()
    assert client.get(reverse("management:unit-list")).status_code == 200
    assert client.get(reverse("management:job-position-list"), {"kind": "CAREER"}).status_code == 200


def test_user_list_filters_by_home_unit(client, unit, career, user_factory):
    placed = user_factory(role=None, username="lotado")
    user_factory(role=None, username="semposto")
    _seat(unit, career, occupant=placed)
    client.force_login(user_factory(role=Role.ADMIN))
    body = client.get(reverse("management:user-list"), {"home_unit": str(unit.pk)}).content.decode()
    assert "lotado" in body and "semposto" not in body
