from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, Notification, Role, RoleAssignment
from governance.models import (
    Contract,
    ContractInstrument,
    ContractStatus,
    GuidingDocument,
    GuidingDocumentVisibility,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    InstitutionalPage,
    InstrumentType,
    PerformanceIndicator,
    PlanningScope,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierStatus,
)
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_document_revision,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_document_revision,
)
from governance.services.oversight import approve_measurement, submit_measurement
from governance.services.publication import (
    approve,
    can_prepare_resource,
    can_see_publication_drafts,
    prepare_draft,
    publication_unit_ids,
    resource_payload,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.templatetags.igovmanager import record_code
from tests.support.access_tokens import mcp_key, rpc
from tests.support.client import refused_post
from tests.support.grc_governance import _catalog as _catalog
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.planning import _cycle
from tests.support.planning_helpers import plan_execution as plan_execution


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize("field", ["slug", "title", "search_text"])
def test_postgresql_protects_published_metadata(contract, unit, user_factory, field):
    if connection.vendor != "postgresql":
        pytest.skip("Database trigger regression requires PostgreSQL.")
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    original = getattr(snapshot, field)
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        PublishedSnapshot.objects.filter(pk=snapshot.pk).update(**{field: "tampered"})
    snapshot.refresh_from_db()
    assert getattr(snapshot, field) == original


@pytest.fixture
def contract(unit):
    supplier = Supplier.objects.create(legal_name="Public Company", tax_id="11222333000181", tax_country="BR")
    contract = Contract.objects.create(
        number="42",
        year=2026,
        object="Infrastructure operations",
        supplier=supplier,
        unit=unit,
        procurement_process="SEI-RESTRITO-123",
        payment_process="SEI-PAGAMENTO-456",
        notes="SEGREDO INTERNO",
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        start_date=timezone.localdate(),
        end_date=timezone.localdate() + timedelta(days=180),
        value=Decimal("1000.00"),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.django_db
def test_publication_unit_ids_batches_resources_by_type(
    unit,
    user_factory,
    django_assert_num_queries,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    services = [
        Service.objects.create(
            name=f"Published service {index}",
            service_type=ServiceType.TECHNICAL,
            description="Technical service",
            unit=unit,
        )
        for index in range(2)
    ]
    publications = [prepare_draft(service, editor) for service in services]

    with django_assert_num_queries(1):
        resolved = publication_unit_ids(publications)

    assert resolved == {publication.pk: str(unit.pk) for publication in publications}


@pytest.mark.django_db
def test_deactivated_global_role_does_not_expose_publication_drafts(user_factory):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="DISABLED_GLOBAL", name="Disabled global role")
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    publication = Publication.objects.create(
        resource_type=PublicationResource.SERVICE,
        slug="private-draft",
        title="Restricted draft",
        draft_payload={"internal": "content not yet published"},
        created_by=user,
        updated_by=user,
    )

    role.active = False
    role.save(update_fields=["active", "updated_at"])

    assert not scoped_publications(user).filter(pk=publication.pk).exists()


@pytest.mark.django_db
def test_editor_cannot_approve_own_draft_and_snapshot_is_whitelisted(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    self_approval_role = AccessRole.objects.create(
        code="SELF_APPROVAL_FLOW_TEST",
        name="Editorial approver to validate distinct authorship",
    )
    self_approval_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.review",
                "publication.content.approve",
                "publication.content.publish",
            }
        )
    )
    RoleAssignment.objects.create(user=editor, role=self_approval_role, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    with pytest.raises(ValidationError):
        approve(publication, editor)
    snapshot = approve(publication, publisher)
    assert set(snapshot.payload) == {
        "number",
        "object",
        "supplier",
        "supplier_cnpj",
        "supplier_tax_country",
        "start_date",
        "end_date",
        "current_value",
        "status",
    }
    assert "SEI-RESTRITO" not in str(snapshot.payload)
    with pytest.raises(ValidationError):
        snapshot.delete()


@pytest.mark.django_db
def test_public_portal_hides_internal_renewal_status(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    # Insert historical content as published; immutable snapshots cannot be edited to seed a fixture.
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={**publication.draft_payload, "renewal_state": "Renewal decision overdue"},
        approved_by=publisher,
    )
    publication.state = PublicationState.PUBLISHED
    publication.save(update_fields=["state", "updated_at"])

    pages = [
        client.get(reverse("public:home")).content.decode(),
        client.get(reverse("public:contracts")).content.decode(),
        client.get(reverse("public:contract-detail", args=[snapshot.slug])).content.decode(),
        client.get(reverse("public:open-data", args=["contracts", "json"])).content.decode(),
    ]
    assert not any("Renewal decision overdue" in page or "renewal attention" in page for page in pages)


@pytest.mark.django_db
def test_publication_without_a_version_is_numbered_on_approval(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    Publication.objects.filter(pk=publication.pk).update(draft_semver="")
    publication.refresh_from_db()
    submit_for_review(publication, editor, publisher)

    snapshot = approve(publication, publisher)

    assert (snapshot.semver, snapshot.revision) == ("0.1.0-alpha.1", 1)
    client.force_login(editor)
    page = client.get(reverse("management:publication-detail", args=[publication.pk])).content.decode()
    assert "Editorial version 1" in page
    assert "0.1.0-alpha.1" not in page


@pytest.mark.django_db
def test_contract_preview_shows_only_fields_of_the_public_payload(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)
    client.force_login(editor)
    page = client.get(reverse("management:publication-detail", args=[publication.pk])).content.decode()
    assert "renewal_state" not in publication.draft_payload
    assert "Term and renewal" not in page


@pytest.mark.django_db
def test_proxy_submission_keeps_draft_editor_out_of_review(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    reviewer_role = AccessRole.objects.create(code="PROXY_EDITOR_REVIEWER", name="Proxy editor reviewer")
    reviewer_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.review",
                "publication.content.approve",
                "publication.content.publish",
            }
        )
    )
    RoleAssignment.objects.create(user=editor, role=reviewer_role, unit=unit)
    submitter = user_factory(role=None)
    submitter_role = AccessRole.objects.create(code="PROXY_SUBMITTER", name="Proxy submitter")
    submitter_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.update",
                "publication.content.reassign",
            }
        )
    )
    RoleAssignment.objects.create(user=submitter, role=submitter_role, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    with pytest.raises(ValidationError):
        submit_for_review(publication, submitter, editor)
    submit_for_review(publication, submitter, publisher)
    Publication.objects.filter(pk=publication.pk).update(reviewer=editor)
    with pytest.raises(ValidationError):
        approve(publication, editor)
    assert not publication.snapshots.exists()


@pytest.mark.django_db
def test_old_snapshot_remains_public_and_can_be_withdrawn_during_a_new_draft(
    client, contract, unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    url = publication.get_absolute_url()
    original = client.get(url)
    assert original.status_code == 200
    assert b"SEI-RESTRITO" not in original.content
    contract.object = "Changed operational object"
    contract.save()
    publication = prepare_draft(contract, editor)
    publication.refresh_from_db()
    assert publication.state == PublicationState.DRAFT
    submit_for_review(publication, editor, publisher)
    still_public = client.get(url)
    assert b"Changed operational object" not in still_public.content
    assert still_public["Cache-Control"].startswith("public")
    client.force_login(editor)
    private = client.get(url)
    assert private["Cache-Control"] == "private, no-store"

    client.force_login(publisher)
    withdrawal_url = reverse("management:publication-withdraw", args=[publication.pk])
    management_page = client.get(
        reverse("management:publication-detail", args=[publication.pk])
    ).content.decode()
    assert withdrawal_url in management_page
    response = client.post(withdrawal_url, {"reason": "Urgent preventive withdrawal."})
    assert response.status_code == 302
    publication.refresh_from_db()
    snapshot.refresh_from_db()
    # The withdrawal takes the live version down; the draft under review keeps its own cycle.
    assert publication.state == PublicationState.REVIEW
    assert snapshot.withdrawn_at is not None
    assert client.get(url).status_code == 404
    approve(publication, publisher)
    client.logout()
    assert b"Changed operational object" in client.get(url).content


@pytest.mark.django_db
def test_readers_see_only_the_published_version_while_editorial_roles_see_drafts(
    client, contract, unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    auditor = user_factory(role=Role.AUDITOR)
    reader = user_factory(role=Role.VIEWER)
    publication = prepare_draft(contract, editor)
    detail = reverse("management:publication-detail", args=[publication.pk])
    api = f"/api/v1/operation/publications/{publication.pk}/"

    def reader_mcp_status():
        _key, raw = mcp_key(reader)
        arguments = {"path": f"operation/publications/{publication.pk}"}
        result = rpc(client, raw, "tools/call", {"name": "get", "arguments": arguments}).json()["result"]
        return result["content"][0]["text"].partition("\n")[0]

    # A draft never published: hidden from the reader on the page, the API and MCP.
    assert not scoped_publications(reader).filter(pk=publication.pk).exists()
    client.force_login(reader)
    assert client.get(detail).status_code == 404
    assert client.get(api).status_code == 404
    assert reader_mcp_status() == "HTTP 404"
    for person in (editor, publisher, auditor):
        assert scoped_publications(person).filter(pk=publication.pk).exists()
        client.force_login(person)
        assert "draft_payload" in client.get(api).json()

    # Published, then reopened as a draft: the reader keeps the published version only.
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    contract.object = "Changed operational object"
    contract.save()
    publication = prepare_draft(contract, editor)
    assert publication.state == PublicationState.DRAFT
    client.force_login(reader)
    data = client.get(api).json()
    assert data["snapshots"] and not {"draft_payload", "returned_payload", "reviewer"} & set(data)
    page = client.get(detail)
    assert page.status_code == 200
    assert "Changed operational object" not in page.content.decode()
    assert "Differences to the current version" not in page.content.decode()
    client.force_login(editor)
    assert "Changed operational object" in client.get(detail).content.decode()


@pytest.mark.django_db
def test_page_managers_read_page_drafts_but_only_published_domain_content(
    client, contract, user_factory, django_assert_num_queries
):
    role = AccessRole.objects.create(code="PAGE_DRAFTER", name="Page drafter")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["publication.pages.read", "publication.pages.update"])
    )
    manager = user_factory(role=role)
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(title="Page draft", slug="page-only", summary="Text", body="Body")
    page_draft = prepare_draft(page, editor)
    domain_draft = prepare_draft(contract, editor)
    api = f"/api/v1/operation/publications/{domain_draft.pk}/"

    assert can_see_publication_drafts(manager, page_draft)
    assert not can_see_publication_drafts(manager, domain_draft)
    with django_assert_num_queries(0):
        assert can_see_publication_drafts(manager, page_draft, units=set(), pages=True)
        assert not can_see_publication_drafts(manager, domain_draft, units=set(), pages=True)
        assert not can_see_publication_drafts(manager, domain_draft, units=set(), pages=False)
    assert set(scoped_publications(manager).values_list("pk", flat=True)) == {page_draft.pk}
    client.force_login(manager)
    assert client.get(api).status_code == 404
    assert client.get(reverse("management:publication-detail", args=[domain_draft.pk])).status_code == 404

    submit_for_review(domain_draft, editor, publisher)
    snapshot = approve(domain_draft, publisher)
    domain_draft = prepare_draft(contract, editor)
    domain_draft.title = "Private replacement title"
    domain_draft.save()
    data = client.get(api).json()
    assert data["title"] == snapshot.title
    assert "draft_payload" not in data
    assert "Private replacement title" not in str(data)
    _, raw = mcp_key(manager)
    result = rpc(
        client,
        raw,
        "tools/call",
        {"name": "get", "arguments": {"path": f"operation/publications/{domain_draft.pk}"}},
    ).json()["result"]
    assert not result["isError"]
    assert "Private replacement title" not in str(result)
    # Page management must not remove independent editorial grants in their own unit.
    RoleAssignment.objects.create(user=manager, role=Role.EDITOR, unit=contract.unit)
    assert can_see_publication_drafts(manager, domain_draft)
    assert can_see_publication_drafts(manager, page_draft)


@pytest.mark.django_db
@pytest.mark.parametrize("unit_editor", [False, True])
def test_institutional_drafts_require_global_editorial_rights(client, unit, user_factory, unit_editor):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    release, control = _catalog(author, "institutional-draft")
    document = GuidingDocument.objects.create(
        code="INSTITUTIONAL-POLICY", kind="POLICY", owner=author, visibility="PUBLISHABLE"
    )
    revision = _draft_revision(document, release, control, author, title="Institutional draft title")
    submit_guiding_document_revision(revision, author, reviewer)
    approve_guiding_document_revision(revision, reviewer)
    publication = prepare_draft(document, editor)
    role = AccessRole.objects.create(code="SCOPED_PUBLICATION_READER", name="Scoped publication reader")
    codes = ["publication.content.read"]
    if unit_editor:
        codes.append("publication.content.update")
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    reader = user_factory(role=role, unit=unit)
    detail = reverse("management:publication-detail", args=[publication.pk])
    api = f"/api/v1/operation/publications/{publication.pk}/"

    assert not can_prepare_resource(reader, document)
    assert not can_see_publication_drafts(reader, publication)
    assert can_see_publication_drafts(editor, publication)
    assert not scoped_publications(reader).filter(pk=publication.pk).exists()
    client.force_login(reader)
    assert client.get(detail).status_code == client.get(api).status_code == 404
    assert (
        publication.title
        not in client.get(
            reverse("management:publication-list"), {"scope_content": "institutional"}
        ).content.decode()
    )
    _key, raw = mcp_key(reader)
    result = rpc(
        client,
        raw,
        "tools/call",
        {"name": "get", "arguments": {"path": f"operation/publications/{publication.pk}"}},
    )
    assert result.json()["result"]["content"][0]["text"].startswith("HTTP 404")

    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    # Ordinary institutional reads remain available after approval, without draft fields.
    data = client.get(api).json()
    assert data["title"] == snapshot.title and "draft_payload" not in data
    assert client.get(detail).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("scope", [PlanningScope.INSTITUTIONAL, PlanningScope.SELECTED_UNITS])
def test_plan_drafts_require_editorial_access_to_the_entire_scope(unit, other_unit, user_factory, scope):
    editor = user_factory(role=Role.EDITOR)
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(
        mode="CONSOLIDATED",
        manager=manager,
        approver=approver,
        unit=unit if scope == PlanningScope.SELECTED_UNITS else None,
        units=(other_unit,) if scope == PlanningScope.SELECTED_UNITS else (),
    )
    plan = cycle.plans.get()
    publication = Publication.objects.create(
        resource_type="PLAN",
        resource_id=plan.pk,
        slug="scope-plan",
        title="Plan draft",
        created_by=editor,
        updated_by=editor,
    )
    scoped_editor = user_factory(role=Role.EDITOR, unit=unit)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    assert not can_see_publication_drafts(scoped_editor, publication)
    assert not scoped_publications(scoped_editor).filter(pk=publication.pk).exists()
    assert not scoped_publications(reader).filter(pk=publication.pk).exists()
    assert scoped_publications(editor).filter(pk=publication.pk).exists()
    RoleAssignment.objects.create(user=scoped_editor, role=Role.EDITOR, unit=other_unit)
    full_scope = scope == PlanningScope.SELECTED_UNITS
    assert can_see_publication_drafts(scoped_editor, publication) == full_scope
    assert scoped_publications(scoped_editor).filter(pk=publication.pk).exists() == full_scope
    PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title="Approved plan",
        payload={},
        approved_by=approver,
    )
    assert scoped_publications(reader).filter(pk=publication.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state", [PublicationState.DRAFT, PublicationState.REVIEW, PublicationState.RETURNED]
)
def test_readers_use_the_approved_title_for_display_search_and_ordering(client, user_factory, state):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    source = InstitutionalPage.objects.create(
        title="Zebra approved page", slug="approved-title", summary="Approved summary", body="Approved body"
    )
    publication = prepare_draft(source, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    publication = prepare_draft(source, editor)
    detail = reverse("management:publication-detail", args=[publication.pk])
    listing = reverse("management:publication-list")

    def get_list(**params):
        return client.get(listing, {"scope_content": "institutional", **params})

    api = f"/api/v1/operation/publications/{publication.pk}/"
    private_title = "Aardvark private editorial title"
    client.force_login(editor)
    assert client.post(detail, {"title": private_title}).status_code == 302
    publication.refresh_from_db()
    if state != PublicationState.DRAFT:
        submit_for_review(publication, editor, publisher)
    if state == PublicationState.RETURNED:
        return_for_revision(publication, publisher, reason="Please revise the title")
    other_source = InstitutionalPage.objects.create(
        title="Middle approved page", slug="middle-title", body="Public"
    )
    other = prepare_draft(other_source, editor)
    submit_for_review(other, editor, publisher)
    approve(other, publisher)

    reader = user_factory(role=Role.VIEWER)
    client.force_login(reader)
    data = client.get(api).json()
    assert data["title"] == snapshot.title
    assert data["state"] == PublicationState.PUBLISHED
    assert "updated_by" not in data and "draft_payload" not in data
    assert data["updated_at"] == data["snapshots"][0]["published_at"]
    for response in (client.get(detail), get_list()):
        content = response.content.decode()
        assert snapshot.title in content and private_title not in content
    assert get_list(q="Aardvark").context["page"].paginator.count == 0
    assert get_list(q="Zebra").context["page"].paginator.count == 1
    assert get_list(state="DRAFT").context["page"].paginator.count == 0
    assert get_list(state="PUBLISHED").context["page"].paginator.count == 2
    for params in ({}, {"sort": "title"}):
        assert [item.pk for item in get_list(**params).context["page"]] == [other.pk, publication.pk]
    overview = client.get(reverse("management:transparency-overview"))
    assert overview.status_code == 200 and private_title not in overview.content.decode()
    assert not overview.context["priorities"]
    _key, raw = mcp_key(reader)
    result = rpc(
        client,
        raw,
        "tools/call",
        {"name": "get", "arguments": {"path": f"operation/publications/{publication.pk}"}},
    )
    content = result.json()["result"]["content"][0]["text"]
    assert snapshot.title in content and private_title not in content
    client.force_login(editor)
    assert client.get(api).json()["title"] == private_title
    assert private_title in client.get(detail).content.decode()
    assert get_list(q="Aardvark").context["page"].paginator.count == 1
    assert [item.pk for item in get_list(sort="title").context["page"]] == [
        publication.pk,
        other.pk,
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("prefetch", [False, True])
def test_serialization_rechecks_snapshot_liveness_after_withdrawal(user_factory, prefetch):
    from governance.serializers import PublicationSerializer

    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    reader = user_factory(role=Role.VIEWER)
    source = InstitutionalPage.objects.create(title="Approved page", slug="withdrawn-page", body="Public")
    publication = prepare_draft(source, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    publication = prepare_draft(source, editor)
    publication.title = "Private draft title"
    publication.save(update_fields=["title", "updated_at"])
    queryset = scoped_publications(reader)
    if prefetch:
        queryset = queryset.prefetch_related("snapshots")
    selected = queryset.get(pk=publication.pk)
    withdraw(publication, publisher, reason="Remove the current public version")
    data = PublicationSerializer(selected, context={"request": SimpleNamespace(user=reader)}).data
    assert not {"title", "slug", "state", "updated_at"} & data.keys()
    assert data["snapshots"][0]["title"] == snapshot.title
    assert publication.title not in str(data)


@pytest.mark.django_db
def test_public_contract_csv_contains_only_snapshot_data(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    response = client.get(reverse("public:contracts-csv"))
    text = b"".join(response.streaming_content).decode("utf-8-sig")
    assert response.status_code == 200
    assert "42/2026" in text
    assert "SEI-RESTRITO" not in text
    assert "SEGREDO INTERNO" not in text
    assert client.get(reverse("public:contracts-csv") + "?ignored=1").status_code == 400


@pytest.mark.django_db
def test_institutional_page_uses_same_approval_flow(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(
        title="Governance structure",
        slug="structure",
        summary="How decisions are made.",
        body="Approved institutional content.",
    )
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    response = client.get("/governance/structure/")
    assert response.status_code == 200
    assert "Approved institutional content" in response.content.decode()


@pytest.mark.django_db
def test_publication_workflow_forms_include_csrf_token(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    page = InstitutionalPage.objects.create(
        title="Page with protected flow",
        slug="protected-flow-page",
        summary="Validates the protection of the editorial form.",
        body="Editorial form content.",
    )
    publication = prepare_draft(page, editor)
    client.force_login(editor)

    response = client.get(reverse("management:publication-detail", args=[publication.pk]))

    assert response.status_code == 200
    assert reverse("management:publication-submit", args=[publication.pk]) in response.content.decode()
    assert b'name="csrfmiddlewaretoken"' in response.content


@pytest.mark.django_db
def test_publisher_from_another_unit_cannot_approve(contract, unit, other_unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    wrong_publisher = user_factory(role=Role.PUBLISHER, unit=other_unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    with pytest.raises(PermissionDenied):
        approve(publication, wrong_publisher)


@pytest.mark.django_db
def test_preparing_existing_resource_does_not_cancel_assigned_publication_review(
    contract,
    unit,
    user_factory,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)

    with pytest.raises(ValidationError, match="is under review"):
        prepare_draft(contract, other_editor)

    publication.refresh_from_db()
    assert publication.state == PublicationState.REVIEW
    assert publication.updated_by == editor
    assert publication.reviewer == publisher
    assert publication.submitted_by == editor


@pytest.mark.django_db
def test_scoped_editor_cannot_replace_another_editors_active_draft(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)

    with pytest.raises(PermissionDenied, match="current editor"):
        prepare_draft(contract, other_editor)

    publication.refresh_from_db()
    assert publication.updated_by == editor


@pytest.mark.django_db
def test_public_routes_and_titles_come_from_the_approved_snapshot(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    publication.title = "Approved title"
    publication.save(update_fields=["title", "updated_at"])
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    approved_url = snapshot.get_absolute_url()

    publication.title = "Title not yet approved"
    publication.slug = "route-not-yet-approved"
    publication.save(update_fields=["title", "slug", "updated_at"])

    approved = client.get(approved_url)
    assert approved.status_code == 200
    assert "Approved title" in approved.content.decode()
    assert "Title not yet approved" not in approved.content.decode()
    assert client.get("/contracts/route-not-yet-approved/").status_code == 404


@pytest.mark.django_db
def test_withdrawal_advances_public_last_modified_validator(
    client, contract, unit, user_factory, monkeypatch
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    now = timezone.now()
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: now - timedelta(days=1))
        clock.setattr(
            PublishedSnapshot._meta.get_field("published_at"),
            "get_default",
            lambda: now - timedelta(days=1),
        )
        approve(publication, publisher)
    before = client.get(reverse("public:contracts"))["ETag"]

    withdraw(publication, publisher, reason="Immediate withdrawal")
    after = client.get(reverse("public:contracts"))["ETag"]

    assert after != before


@pytest.mark.django_db
def test_publication_source_picker_lists_only_eligible_scoped_sources_and_protects_review(
    client, unit, other_unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    review_source = Service.objects.create(
        name="Service already under review",
        service_type=ServiceType.BUSINESS,
        description="Editorial source under review.",
        unit=unit,
    )
    available_source = Service.objects.create(
        name="Service ready to prepare",
        service_type=ServiceType.TECHNICAL,
        description="Eligible editorial source.",
        unit=unit,
    )
    Service.objects.create(
        name="Service outside the editorial scope",
        service_type=ServiceType.TECHNICAL,
        description="Must not appear.",
        unit=other_unit,
    )
    InstitutionalPage.objects.create(
        title="Institutional page without global scope",
        slug="page-outside-editorial-scope",
        summary="Must not appear to a unit editor.",
        body="Content.",
    )
    publication = prepare_draft(review_source, editor)
    submit_for_review(publication, editor, publisher)
    client.force_login(editor)
    picker_url = reverse("management:publication-source-list")

    response = client.get(picker_url)

    assert response.status_code == 200
    body = response.content.decode()
    assert "Service already under review" in body
    assert "Service ready to prepare" in body
    assert "Service outside the editorial scope" not in body
    assert "Institutional page without global scope" not in body
    assert reverse("management:publication-detail", args=[publication.pk]) in body
    assert (
        reverse(
            "management:publication-prepare",
            args=[PublicationResource.SERVICE, review_source.pk],
        )
        not in body
    )
    prepare_url = reverse(
        "management:publication-prepare",
        args=[PublicationResource.SERVICE, available_source.pk],
    )
    assert prepare_url in body
    assert 'name="csrfmiddlewaretoken"' in body
    for value, label in PublicationResource.choices:
        if value == PublicationResource.INDICATOR:
            assert str(label) not in body
        else:
            assert str(label) in body

    filtered = client.get(
        picker_url,
        {
            "q": "ready to prepare",
            "type": PublicationResource.SERVICE,
            "unit": str(unit.pk),
        },
    )
    assert [item["resource_id"] for item in filtered.context["page"]] == [available_source.pk]

    prepared = client.post(prepare_url)
    assert prepared.status_code == 302
    assert Publication.objects.filter(
        resource_type=PublicationResource.SERVICE,
        resource_id=available_source.pk,
    ).exists()


@pytest.mark.django_db
def test_only_current_editor_can_edit_returned_publication(
    client,
    contract,
    unit,
    user_factory,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    administrator = user_factory(role=Role.ADMIN)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Adjust the editorial title.")
    detail_url = reverse("management:publication-detail", args=[publication.pk])

    client.force_login(other_editor)
    rejected = client.post(detail_url, {"title": "Title taken by another editor"})

    assert refused_post(rejected)
    publication.refresh_from_db()
    assert publication.title != "Title taken by another editor"
    assert publication.updated_by == editor

    client.force_login(administrator)
    rejected_admin = client.post(detail_url, {"title": "Title corrected by the administrator"})

    assert rejected_admin.status_code in {403, 404}
    publication.refresh_from_db()
    assert publication.title != "Title corrected by the administrator"
    assert publication.updated_by == editor


@pytest.mark.django_db
def test_indicator_publication_is_refused_on_management_side(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    measurement_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    service = Service.objects.create(
        name="Services portal",
        service_type=ServiceType.BUSINESS,
        description="Digital public service",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="SAT-PORTAL",
        name="Portal satisfaction",
        description="Percentage of satisfied users.",
        unit=unit,
        owner=owner,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get(
            kind=ReferenceValueKind.INDICATOR_UNIT,
            code="PERCENT",
        ),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Internal sample survey.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate() - timedelta(days=60),
        period_end=timezone.localdate() - timedelta(days=31),
        actual_value=Decimal("91.25"),
        measured_by=owner,
    )
    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, owner, measurement_reviewer)
    approve_measurement(measurement, measurement_reviewer)

    # Publication is blocked on the management side even with an approved measurement;
    # the enum value is retained only so historical rows keep resolving.
    assert can_prepare_resource(editor, indicator) is False
    with pytest.raises(ValidationError, match="no longer available"):
        resource_payload(indicator)
    with pytest.raises(ValidationError, match="no longer available"):
        prepare_draft(indicator, editor)
    assert Publication.objects.filter(resource_type=PublicationResource.INDICATOR).count() == 0


@pytest.mark.django_db
def test_legacy_indicator_snapshot_is_not_public(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.INDICATOR,
        resource_id=uuid4(),
        slug="legacy-indicator-without-classification",
        title="Legacy indicator without classification",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={
            "code": "LEGACY-KPI",
            "name": "Legacy indicator without classification",
            "description": "Editorial snapshot predating the classification.",
            "periodicity": "Monthly",
            "unit_of_measure": "%",
            "direction": "Higher is better",
            "target": "90.0000",
            "last_measurement": {
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "value": "91.0000",
                "result": "Target met",
            },
        },
        approved_by=editor,
    )

    unfiltered = client.get(reverse("public:indicators"))
    assert unfiltered.status_code == 404
    assert "Legacy indicator without classification" not in unfiltered.content.decode()
    filtered = client.get(
        reverse("public:indicators"),
        {"level": "STRATEGIC", "nature": "OUTCOME"},
    )
    assert filtered.status_code == 404
    assert "Legacy indicator without classification" not in filtered.content.decode()
    detail = client.get(
        reverse("public:indicator-detail", args=[publication.slug]),
        HTTP_IF_NONE_MATCH=f'"{publication.snapshots.get().checksum}"',
    )
    assert detail.status_code == 404
    client.force_login(editor)
    assert client.get(reverse("public:indicators")).status_code == 404
    assert client.head(reverse("public:indicator-detail", args=[publication.slug])).status_code == 404


@pytest.mark.django_db
def test_indicator_publication_is_refused_for_every_unit(
    unit,
    other_unit,
    user_factory,
):
    unit_of_measure = ReferenceValue.objects.get(
        kind=ReferenceValueKind.INDICATOR_UNIT,
        code="PERCENT",
    )

    def build_indicator(target_unit, service_name):
        owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=target_unit)
        editor = user_factory(role=Role.EDITOR, unit=target_unit)
        service = Service.objects.create(
            name=service_name,
            service_type=ServiceType.BUSINESS,
            description="Monitored service.",
            unit=target_unit,
        )
        indicator = PerformanceIndicator.objects.create(
            code="DISP-01",
            name="Monthly availability",
            description="Consolidated service availability.",
            unit=target_unit,
            owner=owner,
            service=service,
            management_level="OPERATIONAL",
            nature="OUTPUT",
            unit_of_measure=unit_of_measure,
            direction=IndicatorDirection.AT_LEAST,
            target_value=Decimal("99"),
            periodicity=IndicatorPeriodicity.MONTHLY,
            calculation_method="Average of the availability probes.",
        )
        return indicator, editor

    for target_unit, service_name in ((unit, "Corporate portal"), (other_unit, "Administrative portal")):
        indicator, editor = build_indicator(target_unit, service_name)
        assert can_prepare_resource(editor, indicator) is False
        with pytest.raises(ValidationError, match="no longer available"):
            prepare_draft(indicator, editor)


@pytest.mark.django_db
def test_legacy_plan_indicators_are_hidden_and_its_pdf_is_blocked(client, user_factory, monkeypatch):
    from governance import public_views

    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.PLAN,
        resource_id=uuid4(),
        slug="plan-with-internal-indicators",
        title="Plan",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    content = {"indicators": [{"code": "IND-RESTRITO", "name": "Internal result"}]}
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={"title": "Plan", "content": content},
        approved_by=editor,
    )
    response = client.get(
        reverse("public:planning-detail", args=[publication.slug]),
        HTTP_IF_NONE_MATCH=f'"{snapshot.checksum}"',
    )
    assert response.status_code == 200
    assert "IND-RESTRITO" not in response.content.decode()
    assert "Internal result" not in response.content.decode()
    monkeypatch.setattr(
        public_views,
        "get_object_or_404",
        lambda *args, **kwargs: SimpleNamespace(snapshot={"public": content}),
    )
    download = client.get(reverse("public:planning-download", args=[publication.slug]))
    assert download.status_code == 404


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_public_planning_list_renders_plan_card_without_leaking_template_fragments(client, user_factory):
    # The PLAN card used to splice translated fragments around raw values
    # ("{{ kind }} {% translate '· review' %} {{ revision }}" and a lone
    # "to" between two dates), which cannot be reordered by translators.
    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.PLAN,
        resource_id=uuid4(),
        slug="public-plan-card",
        title="Master plan",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={
            "code": "TACT-2026",
            "title": "Master plan",
            "kind": "TACTICAL",
            "revision": 2,
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        },
        approved_by=editor,
    )

    response = client.get(reverse("public:planning"))

    assert response.status_code == 200
    content = response.content.decode()
    # payload.kind stores the raw enum code; the public card now routes it through
    # snapshot_label so it renders as the current-locale display label (this test forces "en").
    assert "IT tactical plan · review 2" in content
    assert f"{record_code('TACT-2026')} · duration of" in content
    assert " to " in content


@pytest.mark.django_db
def test_new_english_publication_defaults_preserve_existing_record_slugs(user_factory, unit, contract):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)
    assert publication.slug.startswith("contract-")
    publication.slug = "contrato-historico-preservado"
    publication.save(update_fields=["slug", "updated_at"])

    refreshed = prepare_draft(contract, editor)

    assert refreshed.pk == publication.pk
    assert refreshed.slug == "contrato-historico-preservado"


@pytest.mark.django_db
def test_guiding_document_approval_notifies_preparer_and_owner_of_outdated_publication(user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-owner")
    author = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-author")
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-reviewer")
    editor = user_factory(role=Role.EDITOR, username="g2-editor")
    publisher = user_factory(role=Role.PUBLISHER, username="g2-publisher")
    release, control = _catalog(author, "g2")
    document = GuidingDocument.objects.create(
        code="POL-G2",
        kind="POLICY",
        owner=owner,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    first = _draft_revision(document, release, control, author, title="Published policy")
    submit_guiding_document_revision(first, author, reviewer)
    approve_guiding_document_revision(first, reviewer)

    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    publication.refresh_from_db()
    assert publication.state == PublicationState.PUBLISHED

    second = _draft_revision(document, release, control, author, number=2, title="Revised policy")
    submit_guiding_document_revision(second, author, reviewer)
    approve_guiding_document_revision(second, reviewer)

    for recipient in (editor, owner):
        notification = Notification.objects.get(
            dedup_key=f"guiding-publication-outdated:{second.pk}:{recipient.pk}"
        )
        assert notification.recipient == recipient
        assert notification.link == reverse("management:publication-detail", kwargs={"pk": publication.pk})

    publication.refresh_from_db()
    assert publication.state == PublicationState.PUBLISHED
    assert AuditEvent.objects.filter(
        action="WORKFLOW_SOURCE_OUTDATED",
        object_type="governance.publication",
        object_id=str(publication.pk),
    ).exists()


@pytest.mark.django_db
def test_home_contract_count_is_not_capped_by_aggregate_limit(client, unit, user_factory, monkeypatch):
    from governance import public_views

    monkeypatch.setattr(public_views, "PUBLIC_AGGREGATE_MAX_ITEMS", 1)
    supplier = Supplier.objects.create(legal_name="Public Company", tax_id="11222333000181", tax_country="BR")
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    for number in ("11", "12", "13"):
        contract = Contract.objects.create(
            number=number,
            year=2026,
            object="Digital services support",
            supplier=supplier,
            unit=unit,
        )
        publication = prepare_draft(contract, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)

    response = client.get(reverse("public:home"))

    assert response.status_code == 200
    assert response.context["counts"]["contracts"] == 3


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_publication_detail_shows_portal_link_only_once_published(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    client.force_login(publisher)

    before = client.get(reverse("management:publication-detail", args=[publication.pk]))
    assert "View on portal" not in before.content.decode()

    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)

    after = client.get(reverse("management:publication-detail", args=[publication.pk]))
    body = after.content.decode()
    assert snapshot.public_url == reverse("public:contract-detail", kwargs={"slug": snapshot.slug})
    assert snapshot.public_url in body
    assert "View on portal" in body


@pytest.mark.django_db
def test_resource_list_paginates_full_unfiltered_count_beyond_cap(client, user_factory, monkeypatch):
    from governance import public_views

    monkeypatch.setattr(public_views, "PUBLIC_SEARCH_MAX_RESULTS", 2)
    editor = user_factory(role=Role.EDITOR)
    for index in range(5):
        publication = Publication.objects.create(
            resource_type=PublicationResource.SERVICE,
            resource_id=uuid4(),
            slug=f"servico-alcance-{index}",
            title=f"Service {index}",
            state=PublicationState.PUBLISHED,
            draft_payload={},
            created_by=editor,
            updated_by=editor,
        )
        PublishedSnapshot.objects.create(
            publication=publication,
            revision=1,
            slug=publication.slug,
            title=publication.title,
            payload={"name": f"Service {index}", "description": "Description", "service_type": "TECHNICAL"},
            approved_by=editor,
        )

    response = client.get(reverse("public:services"))

    assert response.status_code == 200
    assert response.context["page"].paginator.count == 5


@pytest.mark.django_db
def test_resource_list_invalid_query_renders_list_template_with_message(client):
    response = client.get(reverse("public:services"), {"q": "x" * 101})

    assert response.status_code == 400
    body = response.content.decode()
    assert "Search cannot exceed 100 characters." in body
    # The full list page (nav/search form/empty state) still renders, not a bare text response.
    assert "catalog-toolbar" in body


@pytest.mark.django_db
def test_public_pages_index_lists_published_and_hides_withdrawn(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    visible_page = InstitutionalPage.objects.create(
        title="Page visible in the footer",
        slug="footer-visible-page",
        summary="Summary",
        body="Content",
    )
    hidden_page = InstitutionalPage.objects.create(
        title="Page withdrawn from the footer",
        slug="footer-withdrawn-page",
        summary="Summary",
        body="Content",
    )
    visible_publication = prepare_draft(visible_page, editor)
    submit_for_review(visible_publication, editor, publisher)
    approve(visible_publication, publisher)
    hidden_publication = prepare_draft(hidden_page, editor)
    submit_for_review(hidden_publication, editor, publisher)
    approve(hidden_publication, publisher)
    withdraw(hidden_publication, publisher, reason="Outdated content")

    assert reverse("public:pages") in client.get(reverse("public:home")).content.decode()
    body = client.get("/governance/").content.decode()
    assert "Page visible in the footer" in body
    assert "Page withdrawn from the footer" not in body


@pytest.mark.django_db
def test_publication_flags_a_changed_source_and_guides_the_editor_after_return(
    client, contract, unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    detail_url = reverse("management:publication-detail", args=[publication.pk])
    client.force_login(editor)
    page = client.get(detail_url)
    assert page.context["source_url"] == ""
    assert page.context["source_restricted"]
    assert f'href="{reverse("management:contract-detail", args=[contract.pk])}"' not in page.content.decode()
    assert client.get(reverse("management:contract-detail", args=[contract.pk])).status_code == 404
    assert not page.context["source_changed"]

    source_access = RoleAssignment.objects.create(user=editor, role_id=Role.CONTRACT_MANAGER, unit=unit)
    assert client.get(detail_url).context["source_url"] == reverse(
        "management:contract-detail", args=[contract.pk]
    )
    source_access.delete()

    Contract.objects.filter(pk=contract.pk).update(object="Infrastructure operations and support")
    page = client.get(detail_url)
    assert page.context["source_changed"] and page.context["can_update_draft"]
    prepared = client.post(
        reverse("management:publication-prepare", args=[PublicationResource.CONTRACT, contract.pk]),
        follow=True,
    )
    assert [str(message) for message in prepared.context["messages"]] == ["Draft updated."]
    assert not prepared.context["source_changed"]

    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Adjust the editorial title.")
    # The return lands in the editor's queue, as the submission landed in the publisher's.
    queue = client.get(reverse("management:task-list"), {"domain": "publicacoes", "group": "execute"})
    assert [item.description for item in queue.context["page"]] == ["Fix and resend"]
    # Fixing a publication is editorial work: no plan action gates it.
    from work.execution import planning_link_required

    assert not planning_link_required(queue.context["page"][0])
    assert client.get(detail_url).context["show_return"]
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    assert not client.get(detail_url).context["show_return"]


@pytest.mark.django_db
def test_prepare_content_tab_is_only_for_people_who_prepare_drafts(client, unit, user_factory):
    picker = reverse("management:publication-source-list")
    client.force_login(user_factory(role=Role.VIEWER, unit=unit))
    register = client.get(reverse("management:publication-list"))
    assert register.status_code == 200
    assert picker not in register.content.decode()
    assert client.get(picker).status_code == 403

    client.force_login(user_factory(role=Role.EDITOR, unit=unit))
    assert picker in client.get(reverse("management:publication-list")).content.decode()
    assert client.get(picker).status_code == 200


@pytest.mark.django_db
def test_page_url_identifier_comes_from_the_title_and_publication_is_suggested(client, user_factory):
    client.force_login(user_factory(role=Role.EDITOR))
    url = reverse("management:page-create")
    values = {
        "title": "How to request access",
        "summary": "Steps",
        "body": "Open the portal.",
        "navigation_order": 100,
        "active": "on",
    }
    saved = client.post(url, values, follow=True)
    assert InstitutionalPage.objects.filter(slug="how-to-request-access").count() == 1
    [message] = [str(message) for message in saved.context["messages"]]
    assert "Prepare" in message and reverse("management:publication-source-list") in message
    # The same title keeps the identifier unique; one typed by hand is kept.
    client.post(url, values)
    client.post(url, {**values, "title": "Another page", "slug": "custom-id"})
    assert set(InstitutionalPage.objects.values_list("slug", flat=True)) == {
        "how-to-request-access",
        "how-to-request-access-2",
        "custom-id",
    }


@pytest.mark.django_db
def test_returned_publication_says_where_to_fix_keeps_the_reviewer_and_shows_the_changes(
    client, user_factory
):
    editor, publisher = user_factory(role=Role.EDITOR), user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(title="Guide", slug="guide", summary="Steps", body="Old text.")
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Fix the text.")
    notice = Notification.objects.get(recipient=editor, dedup_key__startswith="publication-returned")
    assert "Fix the text." in notice.message
    assert "edit the source record, then choose Update draft" in notice.message
    detail_url = reverse("management:publication-detail", args=[publication.pk])
    client.force_login(editor)
    returned = client.get(detail_url)
    assert "edit the source record" in returned.content.decode()
    # Nothing can have changed yet: the changes panel waits for the updated draft.
    assert not returned.context["since_return"]
    # Fixing the text at its source points on to the returned draft, not to a new publication.
    values = {
        "title": "Guide",
        "slug": "guide",
        "summary": "Steps",
        "body": "New text with https://example.org/guide",
    }
    saved = client.post(
        reverse("management:page-edit", args=[page.pk]), {**values, "navigation_order": 100, "active": "on"}
    )
    [message] = [str(message) for message in get_messages(saved.wsgi_request)]
    assert detail_url in message
    # Updating the draft keeps who reviewed it.
    client.post(reverse("management:publication-prepare", args=[PublicationResource.PAGE, page.pk]))
    draft = client.get(detail_url).content.decode()
    assert f'<option value="{publisher.pk}" selected>' in draft
    client.post(reverse("management:publication-submit", args=[publication.pk]), {"reviewer": publisher.pk})
    # The reviewer sees what changed since the return.
    client.force_login(publisher)
    review = client.get(detail_url)
    assert [
        (item["field"], item["before"], item["after"]) for item in review.context["changes_since_return"]
    ] == [
        (
            InstitutionalPage._meta.get_field("body").verbose_name,
            "Old text.",
            "New text with https://example.org/guide",
        )
    ]
    assert "Changes since the return" in review.content.decode()


def test_publication_diff_labels_keys_that_are_not_fields_and_leaves_out_identifiers_and_hashes():
    from governance.management_views.publications import _payload_diff
    from governance.models import Contract, ICTPlan, ICTPlanRevision

    plan = _payload_diff(
        {
            "plan_revision_id": "1",
            "content_hash": "a",
            "snapshot_sha256": "b",
            "artifact_id": "x",
            "revision": 1,
        },
        {
            "plan_revision_id": "2",
            "content_hash": "c",
            "snapshot_sha256": "d",
            "artifact_id": "y",
            "revision": 2,
        },
        ICTPlan,
        ICTPlanRevision,
    )
    # The revision's own field label, and none of the hash or id rows.
    assert [row["field"] for row in plan] == [
        str(ICTPlanRevision._meta.get_field("revision").verbose_name).capitalize()
    ]
    contract = _payload_diff(
        {"supplier_cnpj": "1", "current_value": "10", "end_date": "2026-01-01"},
        {"supplier_cnpj": "2", "current_value": "20", "end_date": "2027-01-01"},
        Contract,
        None,
    )
    assert [row["field"] for row in contract] == ["Current value", "End date", "Supplier tax identifier"]


@pytest.mark.django_db
def test_publication_diff_names_linked_services_and_a_replaced_source_file(unit):
    from governance.management_views.publications import _payload_diff
    from governance.models import ITProcess

    kept, added = (
        Service.objects.create(
            name=name, service_type=ServiceType.TECHNICAL, description="Technical service", unit=unit
        )
        for name in ("Directory", "Mail")
    )
    rows = _payload_diff(
        {"service_ids": [str(kept.pk)], "source_sha256": "a" * 64},
        {"service_ids": [str(kept.pk), str(added.pk)], "source_sha256": "b" * 64},
        ITProcess,
    )
    # Only these keys changed, yet the public page changes: the reviewer must see them.
    assert {row["field"]: (row["before"], row["after"]) for row in rows} == {
        "Linked services": ("Directory", "Directory, Mail"),
        "Source file (SHA-256)": ("a" * 64, "b" * 64),
    }


@pytest.mark.django_db
def test_public_page_links_addresses_and_shows_the_publication_date(client, user_factory):
    editor, publisher = user_factory(role=Role.EDITOR), user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(
        title="Contacts",
        slug="contacts",
        summary="Where to reach us.",
        body="Visit https://example.org/help <b>today</b>.",
    )
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    html = client.get("/governance/contacts/").content.decode()
    assert 'href="https://example.org/help"' in html and "&lt;b&gt;today&lt;/b&gt;" in html
    from django.utils.formats import date_format

    published = date_format(timezone.localtime(snapshot.published_at), "SHORT_DATE_FORMAT")
    assert f"Published on {published}" in html


@pytest.mark.django_db
def test_updating_the_draft_twice_keeps_the_reviewer_until_a_new_cycle_after_publication(user_factory):
    editor, publisher = user_factory(role=Role.EDITOR), user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(title="Guide", slug="guide", summary="Steps", body="Text.")
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Fix the text.")
    for _ in range(2):
        publication = prepare_draft(page, editor)
        assert publication.state == PublicationState.DRAFT and publication.reviewer == publisher
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    # After a publication the next cycle starts without a reviewer.
    assert prepare_draft(page, editor).reviewer is None


@pytest.mark.django_db
def test_page_identifier_is_regenerated_without_clashing_with_itself_on_edit(client, user_factory):
    client.force_login(user_factory(role=Role.EDITOR))
    values = {"title": "Opening hours", "summary": "", "body": "9 to 5.", "navigation_order": 100}
    client.post(reverse("management:page-create"), values)
    page = InstitutionalPage.objects.get(title="Opening hours")
    assert page.slug == "opening-hours"
    # Clearing the identifier on edit generates it again; the page's own slug is not "taken".
    client.post(reverse("management:page-edit", args=[page.pk]), {**values, "slug": ""})
    page.refresh_from_db()
    assert page.slug == "opening-hours"


@pytest.mark.django_db
def test_generated_page_identifier_never_ends_with_a_hyphen():
    from governance.forms import InstitutionalPageForm

    form = InstitutionalPageForm(
        data={"title": f"{'a' * 199} {'b' * 30}", "body": "Text", "navigation_order": 100}
    )
    assert form.is_valid() and form.cleaned_data["slug"] == "a" * 199


@pytest.mark.django_db
def test_a_concurrent_duplicate_identifier_becomes_a_form_error(client, user_factory, monkeypatch):
    from governance.forms import InstitutionalPageForm

    InstitutionalPage.objects.create(title="Taken", slug="taken", summary="", body="Text")
    # Another save takes the identifier after the form's own uniqueness check.
    monkeypatch.setattr(InstitutionalPageForm, "validate_unique", lambda self: None)
    client.force_login(user_factory(role=Role.EDITOR))
    response = client.post(
        reverse("management:page-create"),
        {"title": "Other", "slug": "taken", "body": "Text", "navigation_order": 100},
    )
    assert response.status_code == 200
    assert "already in use" in str(response.context["form"].errors["slug"])
    assert InstitutionalPage.objects.filter(slug="taken").count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_publication_reviews_lock_the_task_graph_before_the_publication(contract, unit, user_factory):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    # A publication is a task source whose save takes the graph lock: the reviews take it before the row.
    with advisory_lock_before_rows("governance_publication", GRAPH_LOCK):
        publication = prepare_draft(contract, editor)
        submit_for_review(publication, editor, publisher)
        return_for_revision(publication, publisher, reason="Adjust the editorial title.")
        prepare_draft(contract, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)
        withdraw(publication, publisher, reason="Outdated content")


@pytest.mark.django_db
def test_process_publication_stores_codes_and_a_label_in_another_language_is_no_change(unit, user_factory):
    """R4-XCUT-05: codes in the payload, read in the reader's language; an older payload's labels
    (in the preparer's language) compare equal to them."""
    from django.utils import translation

    from governance.management_views.publications import _payload_diff
    from governance.models import ITProcess
    from governance.services.publication import resource_payload
    from governance.snapshot_choices import payload_label
    from tests.support.it_processes import make_process

    process = make_process(
        unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), criticality="CRITICAL"
    )
    payload = resource_payload(process)[2]
    assert (payload["category"], payload["criticality"], payload["lifecycle"]) == (
        "OPERATION",
        "CRITICAL",
        process.lifecycle,
    )
    with translation.override("pt-br"):
        legacy = {
            **payload,
            "category": process.category.display_label,
            "criticality": process.get_criticality_display(),
            "lifecycle": process.get_lifecycle_display(),
        }
    assert legacy["criticality"] != "CRITICAL"
    assert _payload_diff(legacy, payload, ITProcess) == []
    # A real change still shows, in the reader's language.
    assert _payload_diff(legacy, {**payload, "criticality": "HIGH"}, ITProcess) == [
        {"field": "Criticality", "before": "Critical", "after": "High"}
    ]
    assert payload_label("category", "OPERATION") == process.category.display_label
    assert payload_label("category", "A renamed category") == "A renamed category"


def _published_contract(number, unit, editor, publisher, *, language="en"):
    from django.utils import translation

    contract = Contract.objects.create(
        number=number,
        year=2026,
        object=f"Object {number}",
        supplier=Supplier.objects.create(legal_name=f"Supplier {number}"),
        unit=unit,
    )
    with translation.override(language):
        publication = prepare_draft(contract, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)
    return contract, publication


@pytest.mark.django_db
def test_a_publication_stores_status_codes_and_every_reader_sees_one_language(client, unit, user_factory):
    import csv
    import io

    from django.utils import translation

    from governance.management_views.publications import _publication_source

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    for number, language in (("A", "pt-br"), ("B", "en"), ("C", "es")):
        contract, publication = _published_contract(number, unit, editor, publisher, language=language)
        assert publication.draft_payload["status"] == "NORMAL"
        with translation.override("en"):
            assert _publication_source(publication)[2] is False

    with translation.override("en"):
        body = b"".join(client.get(reverse("public:contracts-csv")).streaming_content).decode("utf-8-sig")
        label = str(ContractStatus.NORMAL.label)
    assert {row[-1] for row in csv.reader(io.StringIO(body), delimiter=";")} == {"Status", label}
    data = client.get(reverse("public:open-data", args=["contracts", "csv"])).content.decode("utf-8-sig")
    assert {row["status"] for row in csv.DictReader(io.StringIO(data), delimiter=";")} == {"NORMAL"}


@pytest.mark.django_db
def test_a_status_stored_as_an_older_label_still_reads_and_compares_as_its_code():
    from django.utils import translation

    from governance.snapshot_choices import payload_code, payload_label

    with translation.override("en"):
        assert payload_label("status", "Ativo", "SUPPLIER") == SupplierStatus.ACTIVE.label
        assert payload_label("status", "Andamento normal", "CONTRACT") == ContractStatus.NORMAL.label
        assert payload_code("status", "Activo", "SUPPLIER") == payload_code("status", "ACTIVE", "SUPPLIER")
        # A value that is no known label or code is shown as stored.
        # Labels the status had before they were renamed.
        assert payload_label("status", "Encerrada", "CONTRACT") == ContractStatus.CLOSED.label
        assert payload_label("status", "Cerrado", "CONTRACT") == ContractStatus.CLOSED.label
        assert payload_label("status", "Bloqueada", "SUPPLIER") == SupplierStatus.BLOCKED.label
        assert payload_label("status", "Bloqueados", "SUPPLIER") == SupplierStatus.BLOCKED.label
        assert payload_label("status", "Something else", "CONTRACT") == "Something else"
        assert payload_label("status", "Ativo", "PAGE") == "Ativo"


@pytest.mark.django_db
def test_contract_numbers_that_differ_only_in_punctuation_get_their_own_publication(unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    supplier = Supplier.objects.create(legal_name="Slug Supplier")
    first = Contract.objects.create(number="12-3", year=2026, object="First", supplier=supplier, unit=unit)
    second = Contract.objects.create(number="12 3", year=2026, object="Second", supplier=supplier, unit=unit)

    one = prepare_draft(first, editor)
    two = prepare_draft(second, editor)

    assert one.slug == "contract-12-3-2026"
    assert two.slug == f"contract-12-3-2026-{second.pk}"
    assert prepare_draft(second, editor).slug == two.slug


@pytest.mark.django_db
def test_public_pages_say_when_a_cap_leaves_records_out(client, unit, user_factory, monkeypatch):
    from governance import public_views

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    for number in ("21", "22", "23"):
        _published_contract(number, unit, editor, publisher)
    monkeypatch.setattr(public_views, "PUBLIC_AGGREGATE_MAX_ITEMS", 2)
    monkeypatch.setattr(public_views, "PUBLIC_SEARCH_MAX_RESULTS", 2)

    home = client.get(reverse("public:home"))
    capped = client.get(reverse("public:contracts"), {"q": "Object"})
    whole = client.get(reverse("public:contracts"))

    assert "Adds up only the first 2 published contracts." in home.content.decode()
    assert "Only the first 2 matches are listed." in capped.content.decode()
    assert "matches are listed" not in whole.content.decode()
