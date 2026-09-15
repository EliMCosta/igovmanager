"""Read-request batching must preserve scope and immediate local revocations."""

import pytest

from core.models import AccessRole, Capability, RoleAssignment
from core.permissions import has_action_capability, read_capability_snapshot


@pytest.mark.django_db
def test_read_snapshot_matches_live_scopes_and_does_not_escape(
    unit, other_unit, user_factory, django_assert_num_queries
):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="PERF_SCOPE_TEST", name="Scoped reader")
    role.capabilities.add(Capability.objects.get(pk="management.tasks.read"))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    scopes = [None, "", str(unit.pk), str(other_unit.pk)]
    expected = [
        has_action_capability(user, "management.tasks.manage", "read", unit_id=scope) for scope in scopes
    ]
    with read_capability_snapshot(user), django_assert_num_queries(1):
        for _ in range(10):
            assert [
                has_action_capability(user, "management.tasks.manage", "read", unit_id=scope)
                for scope in scopes
            ] == expected
            assert not has_action_capability(user, "management.tasks.manage", "update", unit_id=str(unit.pk))
    with django_assert_num_queries(2):
        assert has_action_capability(user, "management.tasks.manage", "read")
        assert has_action_capability(user, "management.tasks.manage", "read")


@pytest.mark.django_db
@pytest.mark.parametrize("mutation", ["remove", "deactivate", "delete_assignment", "bulk_deactivate"])
def test_read_snapshot_observes_local_grant_revocation(user_factory, mutation):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="PERF_REVOKE_TEST", name="Revocable role")
    role.capabilities.add(Capability.objects.get(pk="management.tasks.read"))
    assignment = RoleAssignment.objects.create(user=user, role=role)
    with read_capability_snapshot(user):
        assert has_action_capability(user, "management.tasks.manage", "read")
        if mutation == "remove":
            role.capabilities.clear()
        elif mutation == "deactivate":
            role.active = False
            role.save()
        elif mutation == "delete_assignment":
            assignment.delete()
        else:
            AccessRole.objects.filter(pk=role.pk).update(active=False)
        assert not has_action_capability(user, "management.tasks.manage", "read")


@pytest.mark.django_db
def test_write_context_always_uses_live_queries_and_other_users_are_not_cached(
    user_factory, django_assert_num_queries
):
    user = user_factory()
    other = user_factory()
    with read_capability_snapshot(user, enabled=False), django_assert_num_queries(2):
        has_action_capability(user, "management.tasks.manage", "read")
        has_action_capability(user, "management.tasks.manage", "read")
    with read_capability_snapshot(user), django_assert_num_queries(2):
        has_action_capability(other, "management.tasks.manage", "read")
        has_action_capability(other, "management.tasks.manage", "read")


@pytest.mark.django_db
def test_read_snapshot_does_not_retain_grants_from_rolled_back_savepoint(user_factory):
    from django.db import transaction

    user = user_factory(role=None)
    role = AccessRole.objects.create(code="PERF_ROLLBACK", name="Rollback role")
    role.capabilities.add(Capability.objects.get(pk="management.tasks.read"))
    RoleAssignment.objects.create(user=user, role=role)
    with read_capability_snapshot(user):
        assert has_action_capability(user, "management.tasks.manage", "read")
        with pytest.raises(ValueError), transaction.atomic():
            role.active = False
            role.save()
            assert not has_action_capability(user, "management.tasks.manage", "read")
            raise ValueError("Rollback")
        assert has_action_capability(user, "management.tasks.manage", "read")


@pytest.mark.django_db
def test_read_snapshot_normalizes_scope_and_rejects_invalid_uuid(unit, user_factory):
    from django.core.exceptions import ValidationError

    user = user_factory(role=None)
    role = AccessRole.objects.create(code="PERF_UUID", name="UUID scope")
    role.capabilities.add(Capability.objects.get(pk="management.tasks.read"))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    with read_capability_snapshot(user):
        assert has_action_capability(user, "management.tasks.manage", "read", unit_id=str(unit.pk).upper())
        with pytest.raises(ValidationError):
            has_action_capability(user, "management.tasks.manage", "read", unit_id="invalid")


@pytest.mark.django_db
def test_read_snapshot_preserves_superuser_configuration_boundary(user_factory):
    from core.models import CapabilityCode

    user = user_factory(superuser=True)
    with read_capability_snapshot(user):
        assert has_action_capability(user, CapabilityCode.SETTINGS_USERS_MANAGE, "read")
        assert not has_action_capability(user, "management.tasks.manage", "read")
