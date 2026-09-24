import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command


@pytest.mark.django_db(transaction=True)
def test_governance_only_rollback_can_be_reapplied_keeping_grants():
    original = ContentType.objects.get(app_label="core", model="governancesettings")
    change = Group.objects.create(name="Settings editors")
    change.permissions.add(
        Permission.objects.get(content_type=original, codename="change_governancesettings")
    )
    try:
        call_command("migrate", "governance", "0062", verbosity=0)
        ContentType.objects.clear_cache()
        # post_migrate recreated the core label alongside the relabelled original.
        recreated = ContentType.objects.get(app_label="core", model="governancesettings")
        assert recreated.pk != original.pk
        viewers = Group.objects.create(name="Settings viewers")
        viewers.permissions.add(
            Permission.objects.get(content_type=recreated, codename="view_governancesettings")
        )
        change.permissions.add(
            Permission.objects.get(content_type=recreated, codename="change_governancesettings")
        )
    finally:
        call_command("migrate", verbosity=0)
    ContentType.objects.clear_cache()

    assert list(ContentType.objects.filter(model="governancesettings").values_list("pk", "app_label")) == [
        (original.pk, "core")
    ]
    codenames = Permission.objects.filter(content_type=original).values_list("codename", flat=True)
    assert sorted(codenames) == sorted(
        f"{action}_governancesettings" for action in ("add", "change", "delete", "view")
    )
    assert list(change.permissions.values_list("codename", flat=True)) == ["change_governancesettings"]
    assert list(viewers.permissions.values_list("content_type_id", "codename")) == [
        (original.pk, "view_governancesettings")
    ]
