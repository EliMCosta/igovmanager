import json

import pytest
from django.urls import reverse

from core.models import GovernanceSettings, Role
from governance.models import Service, ServiceType
from governance.services.publication import approve, prepare_draft, submit_for_review

pytestmark = pytest.mark.django_db


def _published_service(unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER)
    service = Service.objects.create(
        name="Published e-mail", service_type=ServiceType.TECHNICAL, description="Mail service", unit=unit
    )
    publication = prepare_draft(service, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    return service


def test_public_lists_offer_csv_and_json_open_data(client, unit, user_factory):
    _published_service(unit, user_factory)
    page = client.get(reverse("public:services")).content.decode()
    assert reverse("public:open-data", args=["services", "csv"]) in page

    data = client.get(reverse("public:open-data", args=["services", "json"]))
    assert data.status_code == 200
    payload = json.loads(data.content)
    assert payload["count"] == 1 and payload["records"][0]["name"] == "Published e-mail"

    csv_response = client.get(reverse("public:open-data", args=["services", "csv"]))
    header = csv_response.content.decode("utf-8-sig").splitlines()[0].split(";")
    assert header[:3] == ["slug", "title", "published_at"] and "name" in header
    assert client.get(reverse("public:open-data", args=["users", "json"])).status_code == 404
    assert client.get(reverse("public:open-data", args=["services", "xml"])).status_code == 404
    assert client.get(reverse("public:open-data", args=["services", "json"]), {"q": "x"}).status_code == 400


def test_public_portal_shows_organization_and_accessibility_links(client):
    profile = GovernanceSettings.load()
    profile.organization_name = "Example Department"
    profile.ombudsman_url = "https://ombudsman.example.gov/"
    profile.save()
    home = client.get(reverse("public:home")).content.decode()
    assert "Example Department" in home
    assert 'accesskey="1"' in home and 'id="footer"' in home
    assert "https://ombudsman.example.gov/" in home
    assert reverse("public:accessibility") in home
    assert client.get(reverse("public:accessibility")).status_code == 200


def test_open_data_omits_internal_id_lists(client, unit, user_factory):
    from governance.models import PublishedSnapshot

    _published_service(unit, user_factory)
    PublishedSnapshot.objects.update(payload={"name": "Published e-mail", "service_ids": ["secret"]})
    data = json.loads(client.get(reverse("public:open-data", args=["services", "json"])).content)
    assert "service_ids" not in data["records"][0]


def test_process_open_data_exports_codes_for_old_and_new_snapshots(client, unit, user_factory):
    from django.utils import translation

    from governance.models import PublishedSnapshot
    from governance.services.publication import resource_payload
    from tests.support.it_processes import make_process

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    processes = [
        make_process(unit, owner, code=code, name=name, criticality="CRITICAL")
        for code, name in (("PRC-1", "New style"), ("PRC-2", "Old style"))
    ]
    for process in processes:
        publication = prepare_draft(process, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)
    old = processes[1]
    with translation.override("pt-br"):
        legacy = {
            **resource_payload(old)[2],
            "category": old.category.display_label,
            "criticality": old.get_criticality_display(),
            "lifecycle": old.get_lifecycle_display(),
        }
    PublishedSnapshot.objects.filter(slug=old.slug).update(payload=legacy)
    assert legacy["criticality"] != "CRITICAL"

    data = json.loads(client.get(reverse("public:open-data", args=["processes", "json"])).content)
    assert data["count"] == 2
    shapes = {(record["category"], record["criticality"], record["lifecycle"]) for record in data["records"]}
    assert shapes == {("OPERATION", "CRITICAL", processes[0].lifecycle)}
    csv_text = client.get(reverse("public:open-data", args=["processes", "csv"])).content.decode("utf-8-sig")
    assert legacy["criticality"] not in csv_text
