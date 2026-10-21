from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, ModuleConfiguration, RoleAssignment, UserIdentity
from governance import process_reference as reference
from governance.models import ITProcess, ReferenceValue
from tests.support.bpm import actors as _fixture_actors
from tests.support.it_processes import make_process

actors = _fixture_actors

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def test_create_and_edit_links_without_copying_workflows(client, actors, unit):
    author = actors[0]
    client.force_login(author)
    data = {
        "code": "ORG-1",
        "name": "Organizational measurement",
        "description": "Measure organizational outcomes",
        "purpose": "Improve services",
        "inputs": "Evidence",
        "outputs": "Reviewed results",
        "category": ReferenceValue.objects.get(kind="PROCESS_CATEGORY", code="OPERATION").pk,
        "unit": unit.pk,
        "owner": author.pk,
        "criticality": "MEDIUM",
        "lifecycle": "ACTIVE",
        "next_review": (timezone.localdate() + timedelta(days=90)).isoformat(),
        "workflow_keys": ["measurement-approval", "guiding-documents"],
    }
    response = client.post(reverse("management:process-create"), data)
    assert response.status_code == 302
    process = ITProcess.objects.get()
    assert process.workflow_keys == data["workflow_keys"]
    assert process.reference_key == "" and process.reference_snapshot == {}
    assert not process.bpm_cycles.exists()
    response = client.get(response.url)
    assert b"Supporting iGovManager workflows" in response.content
    assert reference.get("measurement-approval")["name"].encode() in response.content
    response = client.get(reverse("management:process-reference-detail", args=["measurement-approval"]))
    assert list(response.context["linked_processes"]) == [process]
    assert b"Adopt into my unit" not in response.content
    response = client.patch(
        f"/api/v1/portfolio/processes/{process.pk}/",
        {"workflow_keys": ["guiding-documents"]},
        content_type="application/json",
    )
    assert response.status_code == 200
    process.refresh_from_db()
    assert process.workflow_keys == ["guiding-documents"]
    assert process.reference_snapshot == {}
    data["workflow_keys"] = []
    response = client.post(reverse("management:process-edit", args=[process.pk]), data)
    assert response.status_code == 302
    process.refresh_from_db()
    assert process.workflow_keys == []
    assert b"can be performed outside" in client.get(response.url).content


@pytest.mark.parametrize(
    "keys",
    [["unknown"], ["measurement-approval-prepare"], ["measurement-approval"] * 2, "measurement-approval"],
)
def test_invalid_links_rejected_through_model_and_api(client, actors, unit, keys):
    process = make_process(unit, actors[0])
    process.workflow_keys = keys
    with pytest.raises(ValidationError):
        process.full_clean()
    client.force_login(actors[0])
    response = client.patch(
        f"/api/v1/portfolio/processes/{process.pk}/", {"workflow_keys": keys}, content_type="application/json"
    )
    assert response.status_code == 400
    process.refresh_from_db()
    assert process.workflow_keys == []


def test_links_respect_process_scope_and_api_permissions(client, actors, unit, other_unit, user_factory):
    process = make_process(unit, actors[0], workflow_keys=["measurement-approval"])
    outsider = user_factory(role=None)
    role = AccessRole.objects.create(code="LINK_READER", name="Process reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    RoleAssignment.objects.create(user=outsider, role=role, unit=other_unit)
    client.force_login(outsider)
    response = client.get(reverse("management:process-reference-detail", args=["measurement-approval"]))
    assert not response.context["linked_processes"].exists()
    response = client.patch(
        f"/api/v1/portfolio/processes/{process.pk}/", {"workflow_keys": []}, content_type="application/json"
    )
    assert response.status_code in {403, 404}
    process.refresh_from_db()
    assert process.workflow_keys == ["measurement-approval"]


def test_feature_documentation_uses_owning_module_permissions(client, unit, user_factory):
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="INDICATOR_DOCS", name="Indicator reader")
    role.capabilities.add(Capability.objects.get(code="governance.indicators.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    response = client.get(reverse("management:indicator-list"))
    assert response.status_code == 200
    assert b"Workflows for this feature" in response.content
    for key in ["measurement-approval", "measurement-approval-prepare"]:
        assert client.get(reverse("management:process-reference-detail", args=[key])).status_code == 200
    assert (
        client.get(reverse("management:process-reference-diagram", args=["measurement-approval"])).status_code
        == 200
    )
    assert (
        client.get(reverse("management:process-reference-detail", args=["contract-review"])).status_code
        == 403
    )
    assert not ITProcess.objects.exists()


def test_legacy_adoption_endpoint_never_creates_copies(client, actors, unit):
    client.force_login(actors[0])
    url = reverse("management:process-reference-adopt", args=["measurement-approval"])
    for method in (client.get, client.post):
        response = method(url)
        assert response.status_code == 302
        assert "reference/measurement-approval/" in response.url
    assert not ITProcess.objects.exists()


def test_organizational_process_labels_are_translated(client, actors):
    UserIdentity.objects.filter(user=actors[0]).update(preferred_language="pt-br")
    client.force_login(actors[0])
    response = client.get(reverse("management:process-list"), HTTP_ACCEPT_LANGUAGE="pt-br")
    assert "Processos gerenciados" in response.content.decode()
    assert "Fluxos do iGovManager" in response.content.decode()
    assert "Somente leitura" in response.content.decode()
    assert "Fluxos de trabalho da plataforma" not in response.content.decode()
    response = client.get(reverse("management:process-create"), HTTP_ACCEPT_LANGUAGE="pt-br")
    assert "Fluxos do iGovManager que apoiam o processo" in response.content.decode()


def test_platform_processes_are_automatic_grouped_and_read_only(client, actors):
    client.force_login(actors[0])
    response = client.get(reverse("management:process-list"))
    expected = {row["key"] for row in reference.entries().values() if row["level"] == "PROCESS"}
    groups = response.context["platform_groups"]
    assert {row["key"] for group in groups for row in group["processes"]} == expected
    assert len({group["category"]["key"] for group in groups}) == 7
    assert len(groups) == 19
    assert response.content.count(b"data-platform-category") == 7
    assert response.context["filter_total"] is None
    assert response.context["platform_count"] == len(expected)
    assert b"No processes found" not in response.content
    assert response.content.count(b"data-platform-process=") == len(expected)
    assert not ITProcess.objects.exists()
    url = reverse("management:process-reference-detail", args=["measurement-approval"])
    original = reference.get("measurement-approval")
    document = client.get(url)
    assert document.status_code == 200
    assert b"Read only" in document.content
    assert b"Adopt into my unit" not in document.content
    assert b'aria-label="Edit"' not in document.content
    assert client.post(url, {"name": "Changed"}).status_code == 405
    assert client.post("/manage/portfolio/processes/measurement-approval/edit/").status_code == 404
    assert (
        client.patch(
            "/api/v1/portfolio/processes/measurement-approval/",
            {"name": "Changed"},
            content_type="application/json",
        ).status_code
        == 404
    )
    assert reference.get("measurement-approval") == original
    assert not ITProcess.objects.exists()


@pytest.mark.parametrize(
    ("params", "count"),
    [
        ({"lifecycle": ""}, 54),
        ({"lifecycle": "PLANNED"}, 0),
        ({"lifecycle": "SUSPENDED"}, 0),
        ({"lifecycle": "RETIRED"}, 0),
        ({"origin": "organization"}, 0),
        ({"origin": "platform", "q": "GOVTIC-1.1.1"}, 1),
        ({"classification_level": "PROCESS"}, 54),
        ({"classification_level": "TASK"}, 0),
        ({"focus": "active"}, 54),
        ({"focus": "critical"}, 0),
        ({"focus": "overdue"}, 0),
        ({"focus": "priority"}, 0),
        ({"q": "no matching process"}, 0),
    ],
)
def test_platform_process_filters(client, actors, params, count):
    client.force_login(actors[0])
    response = client.get(reverse("management:process-list"), params)
    assert response.status_code == 200
    assert response.context["platform_count"] == count
    assert response.context["filter_total"] == (None if not params.get("origin") else count)


def test_mixed_catalog_preserves_local_editing_and_scope(client, actors, unit, other_unit, user_factory):
    author = actors[0]
    process = make_process(unit, author, name="Local process")
    client.force_login(author)
    url = reverse("management:process-list")
    response = client.get(url)
    assert response.context["filter_total"] is None
    assert list(response.context["page"]) == [process]
    assert client.get(reverse("management:process-detail", args=[process.pk])).context["can_edit"]
    assert client.get(reverse("management:process-edit", args=[process.pk])).status_code == 200
    assert list(client.get(url, {"origin": "organization"}).context["page"]) == [process]
    assert not list(client.get(url, {"origin": "platform"}).context["page"])
    assert not client.get(url, {"owner": author.pk}).context["platform_groups"]
    assert client.get(url, {"origin": "unknown"}).status_code == 404
    assert client.get(url, {"lifecycle": "unknown"}).status_code == 400

    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="CATALOG_READER", name="Catalog reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=other_unit)
    client.force_login(reader)
    response = client.get(url)
    assert response.status_code == 200
    assert not list(response.context["page"])
    assert response.context["platform_count"] == 54
    assert (
        client.get(reverse("management:process-reference-detail", args=["measurement-approval"])).status_code
        == 200
    )
    assert client.get(reverse("management:process-edit", args=[process.pk])).status_code in {403, 404}
    assert ITProcess.objects.count() == 1
