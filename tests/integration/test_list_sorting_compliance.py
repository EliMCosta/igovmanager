import pytest
from django.urls import reverse

from compliance.models import ComplianceProgram
from core.models import AuditEvent, Role

pytestmark = pytest.mark.django_db


def _get(client, url, sort, **params):
    response = client.get(url, {"sort": sort, **params})
    assert response.status_code == 200
    return response


def test_program_list_sorts_by_code_both_ways(client, user_factory):
    ComplianceProgram.objects.create(code="SORT-B", name="Bravo")
    ComplianceProgram.objects.create(code="SORT-A", name="Alfa")
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    scope = {"scope_content": "institutional", "scope_unit": "all", "q": "SORT-"}
    url = reverse("compliance:program-list")

    ascending = _get(client, url, "code", **scope)
    descending = _get(client, url, "-code", **scope)

    assert [item.code for item in ascending.context["page"]] == ["SORT-A", "SORT-B"]
    assert [item.code for item in descending.context["page"]] == ["SORT-B", "SORT-A"]
    assert 'aria-sort="ascending"' in ascending.content.decode()
    assert 'aria-sort="descending"' in descending.content.decode()


def test_audit_list_sorts_by_action_both_ways(client, user_factory):
    AuditEvent.append(action="SORT.B", object_type="core.user", object_id="1", actor=None)
    AuditEvent.append(action="SORT.A", object_type="core.user", object_id="1", actor=None)
    client.force_login(user_factory(role=Role.AUDITOR))
    url = reverse("management:audit-list")

    ascending = _get(client, url, "action", q="SORT.")
    descending = _get(client, url, "-action", q="SORT.")

    assert [event.action for event in ascending.context["page"]] == ["SORT.A", "SORT.B"]
    assert [event.action for event in descending.context["page"]] == ["SORT.B", "SORT.A"]
    assert 'aria-sort="ascending"' in ascending.content.decode()


def test_user_list_sorts_by_name_both_ways(client, user_factory):
    user_factory(role=None, username="sort-b")
    user_factory(role=None, username="sort-a")
    client.force_login(user_factory(role=Role.ADMIN))
    url = reverse("management:user-list")

    ascending = _get(client, url, "name", q="sort-")
    descending = _get(client, url, "-name", q="sort-")

    assert [item.username for item in ascending.context["page"]] == ["sort-a", "sort-b"]
    assert [item.username for item in descending.context["page"]] == ["sort-b", "sort-a"]
    assert 'aria-sort="descending"' in descending.content.decode()


def test_release_registration_header_sorts_only_on_the_releases_tab(client, user_factory):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    releases = _get(client, reverse("management:release-list"), "code")
    documents = _get(client, reverse("management:release-workspace", args=["documents"]), "code")

    assert 'aria-sort="ascending"' in releases.content.decode()
    assert "aria-sort" not in documents.content.decode()
