import pytest
from django.urls import reverse
from django.utils import timezone

from governance.service_management_models import ServiceImprovement
from tests.support.architecture import element
from tests.support.releases import release_actor as _release_actor
from tests.support.releases import release_reviewer as _release_reviewer
from tests.support.releases import release_setup as _release_setup

release_actor = _release_actor
release_reviewer = _release_reviewer
release_setup = _release_setup

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("access", ["none", "own_unit", "other_unit"])
@pytest.mark.parametrize("workspace", ["architecture", "service-management", "release-list"])
def test_workspace_renders_only_permitted_records(
    client, user_factory, unit, other_unit, release_setup, access, workspace
):
    from core.models import AccessRole, RoleAssignment

    owner = release_setup["actor"]
    url = reverse("management:" + workspace)
    if workspace == "architecture":
        record = element(owner, unit, "WORKSPACE-ARCHITECTURE")
        detail = reverse("management:architecture-detail", args=["elements", record.pk])
        page_key = "page_obj"
    elif workspace == "service-management":
        record = ServiceImprovement.objects.create(
            owner=owner,
            unit=unit,
            title="WORKSPACE-IMPROVEMENT",
            source_key="workspace-test",
            expected_result="Improved service",
            due_date=timezone.localdate(),
        )
        detail = reverse("management:service-management-detail", args=["improvements", record.pk])
        # The landing is an overview; the records are listed in their tab.
        url = reverse("management:service-management-list", args=["improvements"])
        page_key = "page"
    else:
        record = release_setup["release"]
        detail = reverse("management:release-detail", args=[record.pk])
        page_key = "page"
    actor = user_factory(role=None)
    if access != "none":
        RoleAssignment.objects.create(
            user=actor,
            role=AccessRole.objects.get(pk="RELEASE_TEST"),
            unit=unit if access == "own_unit" else other_unit,
        )
    client.force_login(actor)
    response = client.get(url)
    if access != "own_unit":
        assert client.get(detail).status_code in {403, 404}
    if access == "none":
        # Without read the workspace answers 403 instead of an empty list.
        assert response.status_code == 403
        return
    assert response.status_code == 200
    assert list(response.context[page_key].object_list) == ([record] if access == "own_unit" else [])
    if access != "own_unit":
        assert detail.encode() not in response.content


@pytest.mark.parametrize("workspace", ["architecture", "service-management", "release-list"])
def test_workspace_still_requires_login(client, workspace):
    assert client.get(reverse("management:" + workspace)).status_code == 302
