from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, OrganizationUnit, Role, RoleAssignment
from core.permissions import has_action_capability
from governance.models import GovernanceBody, GovernanceDecision, GuidingDocument
from tests.support.client import institutional_url, refused_post
from tests.support.grc_governance import _catalog, _draft_revision

pytestmark = pytest.mark.django_db


def actor(*caps, unit=None):
    user = get_user_model().objects.create_user(username=f"audit-{uuid4().hex[:12]}")
    if caps:
        grant(user, caps, unit)
    return user


def grant(user, caps, unit=None):
    role = AccessRole.objects.create(code=f"AUDIT-{uuid4().hex[:12]}", name="Audit diagnostic")
    found = list(Capability.objects.filter(code__in=caps))
    assert len(found) == len(caps), (caps, [c.code for c in found])
    role.capabilities.set(found)
    RoleAssignment.objects.create(user=user, role=role, unit=unit)


def unit(code):
    return OrganizationUnit.objects.create(code=code, name=code)


def owner():
    user = actor()
    RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER)
    return user


def test_no_permission_navigation(client):
    user = actor()
    client.force_login(user)
    response = client.get(reverse("management:task-list"))
    assert not any(g["key"] == "governance" for g in response.context["management_sidebar"])
    palette = response.context["command_palette_entries"]
    assert not any(e["url"] == reverse("management:architecture") for e in palette)
    assert not has_action_capability(user, "governance.architecture.read", "read")
    # The pages the menu hides answer 403 instead of an empty list.
    assert client.get(reverse("management:organization")).status_code == 403
    assert client.get(reverse("management:architecture")).status_code == 403
    assert client.get(reverse("management:architecture-matrices")).status_code == 403


def test_architecture_read_only_actions(client):
    u = unit("ARCH")
    user = actor("governance.architecture.read", unit=u)
    client.force_login(user)
    response = client.get(reverse("management:architecture"))
    for name in ["architecture-capture", "architecture-import", "architecture-export"]:
        assert reverse("management:" + name).encode() not in response.content
    assert client.get(reverse("management:architecture-export")).status_code == 403
    assert (
        client.post(
            reverse("management:architecture-capture"), {"unit": str(u.pk), "title": "Probe"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("management:architecture-import"),
            {"unit": str(u.pk), "content": "code,title,kind\nTEST,Probe,PROCESS\n"},
        ).status_code
        == 403
    )


def test_organization_configuration_gates(client):
    user = actor("settings.reference-data.read", "settings.reference-data.update")
    client.force_login(user)
    page = client.get(reverse("management:organization"))
    target = reverse("management:governance-profile-edit")
    assert target.encode() in page.content
    assert client.get(target).status_code == 200
    user = actor("settings.units.read", "settings.units.update")
    client.force_login(user)
    page = client.get(reverse("management:organization"))
    target = reverse("management:unit-list")
    assert target.encode() in page.content
    assert client.get(target).status_code == 200


def decision(u, suffix):
    responsible = owner()
    body = GovernanceBody.objects.create(
        code="BODY-" + suffix, name="Body " + suffix, unit=u, mandate="Test", chair=responsible
    )
    item = GovernanceDecision.objects.create(
        reference="DEC-" + suffix,
        title="Decision " + suffix,
        unit=u,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Test",
        rationale="Test",
        owner=responsible,
    )
    return body, item


def test_edit_links_respect_record_scope(client):
    a, b = unit("UA"), unit("UB")
    user = actor("governance.strategy.read", "governance.strategy.update", unit=a)
    grant(user, ["governance.strategy.read"], b)
    body, item = decision(b, "B")
    client.force_login(user)
    for list_name, edit_name, obj in [
        ("decision-list", "decision-edit", item),
        ("organization", "governance-body-edit", body),
    ]:
        response = client.get(reverse("management:" + list_name))
        edit = reverse("management:" + edit_name, args=[obj.pk])
        assert edit.encode() not in response.content
        assert client.get(edit).status_code == 403


def test_read_only_decision_proposal(client):
    u = unit("DEC")
    user = actor("governance.strategy.read", unit=u)
    _, item = decision(u, "READ")
    client.force_login(user)
    response = client.get(reverse("management:decision-detail", args=[item.pk]))
    url = reverse("management:planning-value-refer", args=["decision", item.pk])
    assert url.encode() not in response.content
    assert refused_post(client.post(url))


def test_draft_document_search(client):
    u = unit("DOC")
    user = actor("governance.guiding_documents.read", unit=u)
    document = GuidingDocument.objects.create(code="DOC-SEARCH", kind="POLICY", unit=u, owner=owner())
    release, control = _catalog(document.owner)
    revision = _draft_revision(document, release, control, document.owner, title="Unique draft title")
    client.force_login(user)
    url = reverse("management:guiding-document-list")
    response = client.get(url, {"status": "DRAFT"})
    assert document in list(response.context["page"])
    for query in [revision.title, revision.reference]:
        response = client.get(url, {"status": "DRAFT", "q": query})
        assert response.context["page"].paginator.count == 1


def test_architecture_breadcrumbs(client):
    unit("ARCH-NAV")
    user = actor("governance.architecture.read", "governance.architecture.import")
    client.force_login(user)
    states = []
    for url in [
        reverse("management:architecture-list", args=["relations"]),
        reverse("management:architecture-list", args=["snapshots"]),
        reverse("management:architecture-matrices"),
        reverse("management:architecture-import"),
    ]:
        response = client.get(url)
        assert response.status_code == 200
        nav = response.context["management_navigation"]
        states.append(nav["breadcrumbs"])
        assert len(nav["local_navigation"]["primary"]) == 6
        assert sum(link["active"] for link in nav["local_navigation"]["primary"]) == 1
    assert len({str(state[-1]["label"]) for state in states}) == 4


def test_document_revision_create_gate(client):
    u = unit("DOC-CREATE")
    responsible = owner()
    document = GuidingDocument.objects.create(code="DOC-CREATE", kind="POLICY", unit=u, owner=responsible)
    update_user = actor("governance.guiding_documents.read", "governance.guiding_documents.update", unit=u)
    create_user = actor("governance.guiding_documents.read", "governance.guiding_documents.create", unit=u)
    url = reverse("management:guiding-document-revision-create", args=[document.pk])
    client.force_login(update_user)
    assert (
        url.encode()
        not in client.get(reverse("management:guiding-document-detail", args=[document.pk])).content
    )
    assert client.get(url).status_code == 403
    client.force_login(create_user)
    assert (
        url.encode() in client.get(reverse("management:guiding-document-detail", args=[document.pk])).content
    )
    assert client.get(url).status_code == 200


def test_document_submit_gate(client):
    from django.core.exceptions import PermissionDenied

    from governance.services.guiding_documents import submit_revision

    u = unit("DOC-SUBMIT")
    responsible = owner()
    document = GuidingDocument.objects.create(code="DOC-SUBMIT", kind="POLICY", unit=u, owner=responsible)
    release, control = _catalog(responsible)
    revision = _draft_revision(document, release, control, responsible)
    editor = actor("governance.guiding_documents.read", "governance.guiding_documents.update", unit=u)
    publisher = actor("governance.guiding_documents.read", "governance.guiding_documents.publish", unit=u)
    reviewer = actor("governance.guiding_documents.read", "governance.guiding_documents.review", unit=u)
    url = reverse("management:guiding-document-detail", args=[document.pk])
    client.force_login(editor)
    response = client.get(url)
    assert not response.context["revisions"][0].workflow["can_submit"]
    with pytest.raises(PermissionDenied):
        submit_revision(revision, editor, reviewer)
    client.force_login(publisher)
    response = client.get(url)
    assert response.context["revisions"][0].workflow["can_submit"]
    assert has_action_capability(
        publisher, "governance.guiding_documents.manage", "publish", unit_id=str(u.pk)
    )


def test_governance_menu_respects_modules_and_all_assigned_units(client):
    from core.models import ModuleConfiguration
    from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY

    a, b = unit("NAV-A"), unit("NAV-B")
    user = actor("governance.architecture.read", unit=a)
    grant(user, ["governance.strategy.read"], b)
    client.force_login(user)
    session = client.session
    session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(b.pk)
    session.save()
    response = client.get(reverse("management:organization"))
    group = next(g for g in response.context["management_sidebar"] if g["key"] == "governance")
    assert {"architecture", "decisions"} <= {item["key"] for item in group["items"]}
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["section-governance"]})
    response = client.get(reverse("management:task-list"))
    assert not any(g["key"] == "governance" for g in response.context["management_sidebar"])
    assert not any("/governance/" in link["url"] for link in response.context["command_palette_entries"])


def test_scf_search_and_pagination_count_every_visible_row(client):
    responsible = owner()
    _catalog(responsible)
    client.force_login(responsible)
    url = reverse("management:guiding-document-list")
    response = client.get(url, {**{"q": "scf"}, "scope_content": "institutional", "scope_unit": "all"})
    assert response.context["filter_total"] == 1
    assert list(response.context["page"])[0].is_scf_catalog
    for index in range(30):
        GuidingDocument.objects.create(code=f"DOC-{index:02}", kind="POLICY", owner=responsible)
    first, last = (
        client.get(institutional_url(url)).context["page"],
        client.get(url, {**{"page": 2}, "scope_content": "institutional", "scope_unit": "all"}).context[
            "page"
        ],
    )
    assert first.paginator.count == last.paginator.count == 31
    assert len(first) == 30 and len(last) == 1
    ids = [item.pk for item in first if not getattr(item, "is_scf_catalog", False)] + [
        item.pk for item in last
    ]
    assert len(set(ids)) == 30


def test_document_approval_and_revocation_controls_match_services(client):
    from governance.services.guiding_documents import approve_revision, submit_revision

    u = unit("DOC-REVIEW")
    responsible = owner()
    document = GuidingDocument.objects.create(code="DOC-REVIEW", kind="POLICY", unit=u, owner=responsible)
    release, control = _catalog(responsible)
    revision = _draft_revision(document, release, control, responsible)
    reviewer = actor("governance.guiding_documents.read", "governance.guiding_documents.review", unit=u)
    submit_revision(revision, responsible, reviewer)
    detail = reverse("management:guiding-document-detail", args=[document.pk])
    approve = reverse("management:guiding-document-revision-approve", args=[revision.pk])
    return_url = reverse("management:guiding-document-revision-return", args=[revision.pk])
    client.force_login(reviewer)
    response = client.get(detail)
    assert approve.encode() not in response.content
    assert return_url.encode() in response.content
    grant(reviewer, ["governance.guiding_documents.read", "governance.guiding_documents.approve"], u)
    assert approve.encode() in client.get(detail).content
    approve_revision(revision, reviewer)
    editor = actor("governance.guiding_documents.read", "governance.guiding_documents.update", unit=u)
    publisher = actor("governance.guiding_documents.read", "governance.guiding_documents.publish", unit=u)
    revoke = reverse("management:guiding-document-revision-revoke", args=[revision.pk])
    client.force_login(editor)
    assert revoke.encode() not in client.get(detail).content
    client.force_login(publisher)
    assert revoke.encode() in client.get(detail).content


@pytest.mark.django_db
def test_empty_list_in_a_narrowed_scope_offers_to_widen_it(client, unit, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(user)
    url = reverse("management:contract-list")

    narrowed = client.get(url, {"scope_unit": str(unit.pk), "scope_mode": "own"}).content.decode()
    assert "Show all units in my scope" in narrowed
    assert "scope_unit=all" in narrowed.split("Show all units in my scope")[0].rsplit("<a ", 1)[1]
    assert "Show all units in my scope" not in client.get(url, {"scope_unit": "all"}).content.decode()
