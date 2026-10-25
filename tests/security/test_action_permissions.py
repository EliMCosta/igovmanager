from datetime import date
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import RequestFactory
from django.urls import reverse

from compliance.models import ComplianceProgram, EvidenceArtifact, EvidenceKind
from compliance.permissions import can_download_evidence
from core.access_control import ensure_access_catalog
from core.models import AccessRole, CapabilityCode, RoleAssignment
from core.permissions import action_capability_candidates, has_action_capability, scope_queryset
from governance.models import (
    Application,
    IndicatorMeasurement,
    RelationKind,
    Service,
    ServiceType,
    TopologyEdge,
)
from tests.support.client import staff_user
from tests.support.financial_permissions import grant_financial_operator


@pytest.fixture
def grant(db):
    ensure_access_catalog()

    def assign(user, codes, unit=None):
        role = AccessRole.objects.create(code=f"ACTION_TEST_{AccessRole.objects.count()}", name="Test role")
        role.capabilities.set(codes)
        RoleAssignment.objects.create(user=user, role=role, unit=unit)
        return role

    return assign


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["approve", "publish", "execute", "reassign"])
def test_review_does_not_grant_other_actions(grant, user_factory, unit, action):
    user = user_factory(role=None)
    capability = CapabilityCode.CHANGES_REVIEW
    resource = capability.rsplit(".", 1)[0]
    grant(user, [f"{resource}.read", f"{resource}.review"], unit)
    assert has_action_capability(user, capability, "review", unit_id=str(unit.pk))
    assert not has_action_capability(user, capability, action, unit_id=str(unit.pk))
    assert not scope_queryset(
        unit.__class__.objects.filter(pk=unit.pk),
        user,
        field="pk",
        roles=action_capability_candidates(capability, action),
    ).exists()
    grant(user, [f"{resource}.read", f"{resource}.{action}"], unit)
    assert has_action_capability(user, capability, action, unit_id=str(unit.pk))


@pytest.mark.django_db
def test_evidence_export_uses_program_scope(grant, user_factory, unit, other_unit):
    user = user_factory(role=None)
    grant(user, ["compliance.read", "compliance.export"], unit)
    grant(user, ["compliance.read"], other_unit)
    evidence = []
    for index, scope in enumerate([unit, other_unit, None]):
        program = ComplianceProgram.objects.create(code=f"E{index}", name="Evidence", unit=scope)
        evidence.append(
            EvidenceArtifact.objects.create(
                program=program,
                kind=EvidenceKind.LINK,
                title="Evidence",
                url="https://example.com/evidence",
                uploaded_by=user,
            )
        )
    assert can_download_evidence(user, evidence[0])
    assert not can_download_evidence(user, evidence[1])
    assert not can_download_evidence(user, evidence[2])
    grant(user, ["compliance.read", "compliance.export"])
    assert all(can_download_evidence(user, item) for item in evidence)


@pytest.mark.django_db
def test_shared_evidence_requires_export_in_a_child_unit(grant, user_factory, unit, other_unit):
    user = user_factory(role=None)
    grant(user, ["compliance.read", "compliance.export"], unit)
    grant(user, ["compliance.read"], other_unit)
    parent = ComplianceProgram.objects.create(code="PARENT", name="Parent")
    child = ComplianceProgram.objects.create(code="CHILD", name="Child", unit=other_unit, parent=parent)
    evidence = EvidenceArtifact.objects.create(
        program=parent,
        kind=EvidenceKind.LINK,
        title="Shared",
        url="https://example.com/evidence",
        uploaded_by=user,
        shared_with_descendants=True,
    )
    assert not can_download_evidence(user, evidence)
    child.unit = unit
    child.save()
    assert can_download_evidence(user, evidence)
    evidence.shared_with_descendants = False
    evidence.save()
    assert not can_download_evidence(user, evidence)


@pytest.mark.django_db
def test_admin_create_checks_submitted_unit(client, grant, user_factory, unit, other_unit):
    user = user_factory(role=None)
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    grant(user, ["portfolio.services.read", "portfolio.services.create"], unit)
    grant(user, ["portfolio.services.read"], other_unit)
    client.force_login(user)
    data = {
        "name": "Admin service",
        "service_type": ServiceType.BUSINESS,
        "description": "Service",
        "criticality": "MEDIUM",
        "lifecycle": "ACTIVE",
        "unit": str(other_unit.pk),
    }
    url = reverse("admin:governance_service_add")
    response = client.post(url, data)
    assert response.status_code == 403
    assert not Service.objects.filter(name=data["name"]).exists()
    data["unit"] = str(unit.pk)
    response = client.post(url, data)
    assert response.status_code == 302
    assert Service.objects.filter(name=data["name"], unit=unit).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("move_out", [True, False])
def test_admin_update_checks_original_and_destination_scope(grant, user_factory, unit, other_unit, move_out):
    user = user_factory(role=None)
    grant(user, ["portfolio.services.read", "portfolio.services.update"], unit)
    grant(user, ["portfolio.services.read"], other_unit)
    original_unit, destination = (unit, other_unit) if move_out else (other_unit, unit)
    service = Service.objects.create(
        name="Moving",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=original_unit,
    )
    request = RequestFactory().post("/")
    request.user = user
    service.unit = destination
    with pytest.raises(PermissionDenied):
        admin.site._registry[Service].save_model(request, service, None, True)
    service.refresh_from_db()
    assert service.unit == original_unit


@pytest.mark.django_db
def test_admin_related_scopes(grant, user_factory, unit, other_unit):
    from governance.models import PerformanceIndicator, ReferenceValue

    user = user_factory(role=None)
    grant(user, ["portfolio.topology.read", "portfolio.topology.create", "governance.indicators.read"], unit)
    request = RequestFactory().get("/")
    request.user = user
    services = [
        Service.objects.create(
            name=f"Service {index}",
            service_type=ServiceType.TECHNICAL,
            description="Service",
            unit=scope,
        )
        for index, scope in enumerate([unit, unit, other_unit])
    ]
    visible = TopologyEdge.objects.create(
        source=services[0].topology_node,
        target=services[1].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    outgoing = TopologyEdge.objects.create(
        source=services[0].topology_node,
        target=services[2].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    incoming = TopologyEdge.objects.create(
        source=services[2].topology_node,
        target=services[1].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    edge_admin = admin.site._registry[TopologyEdge]
    assert set(edge_admin.get_queryset(request)) == {visible}
    assert edge_admin.has_view_permission(request, visible)
    for edge in [outgoing, incoming]:
        assert not edge_admin.has_view_permission(request, edge)
        with pytest.raises(PermissionDenied):
            edge_admin.save_model(request, edge, None, False)
    measure_unit = ReferenceValue.objects.create(kind="INDICATOR_UNIT", code="TEST", label="Test")
    measurements = []
    for index, scope in enumerate([unit, other_unit]):
        indicator = PerformanceIndicator.objects.create(
            code=f"I{index}",
            name="Indicator",
            description="Indicator",
            unit=scope,
            owner=user,
            unit_of_measure=measure_unit,
            service=services[0 if index == 0 else 2],
            management_level="OPERATIONAL",
            nature="OUTPUT",
            direction="AT_LEAST",
            target_value=1,
            periodicity="MONTHLY",
            calculation_method="Count",
        )
        measurements.append(
            IndicatorMeasurement.objects.create(
                indicator=indicator,
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 31),
                actual_value=1,
                measured_by=user,
            )
        )
    measurement_admin = admin.site._registry[IndicatorMeasurement]
    assert list(measurement_admin.get_queryset(request)) == [measurements[0]]
    assert measurement_admin.has_view_permission(request, measurements[0])
    assert not measurement_admin.has_view_permission(request, measurements[1])


@pytest.mark.django_db
def test_contract_inline_permissions_use_parent_scope(grant, user_factory, unit, other_unit):
    from governance.admin import AssignmentInline, InstrumentInline
    from governance.models import Contract, Supplier

    user = user_factory(role=None)
    grant(
        user,
        ["contracts.inspection.read", "contracts.inspection.create", "contracts.inspection.update"],
        unit,
    )
    supplier = Supplier.objects.create(legal_name="Supplier")
    request = RequestFactory().get("/")
    request.user = user
    for scope in [unit, other_unit]:
        contract = Contract.objects.create(
            number=scope.code,
            year=2026,
            object="Contract",
            supplier=supplier,
            unit=scope,
        )
        for inline_class in [AssignmentInline, InstrumentInline]:
            inline = inline_class(Contract, admin.site)
            assert inline.has_view_permission(request, contract) == (scope == unit)
            assert inline.has_add_permission(request, contract) == (scope == unit)
            assert inline.has_change_permission(request, contract) == (scope == unit)


@pytest.mark.django_db
def test_read_does_not_grant_review_scope(grant, user_factory, unit):
    user = user_factory(role=None)
    resource = CapabilityCode.CHANGES_REVIEW.rsplit(".", 1)[0]
    grant(user, [f"{resource}.read"], unit)
    assert not has_action_capability(user, CapabilityCode.CHANGES_REVIEW, "review")
    assert not scope_queryset(
        unit.__class__.objects.all(),
        user,
        field="pk",
        roles=action_capability_candidates(CapabilityCode.CHANGES_REVIEW, "review"),
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model_name", "resource"),
    [
        ("PerformanceIndicator", "governance.indicators"),
        ("ChangeAssessment", "governance.changes"),
        ("ContinuityPlan", "governance.continuity"),
        ("ContinuityExercise", "governance.continuity"),
        ("SupplierEvaluation", "governance.supplier-evaluations"),
    ],
)
def test_admin_requires_resource_permissions(grant, user_factory, unit, other_unit, model_name, resource):
    from types import SimpleNamespace

    from django.apps import apps

    user = user_factory(role=None)
    grant(user, ["governance.strategy.read", "governance.strategy.update"], unit)
    request = RequestFactory().get("/")
    request.user = user
    model_admin = admin.site._registry[apps.get_model("governance", model_name)]
    assert not model_admin.has_view_permission(request)
    assert not model_admin.has_change_permission(request)

    grant(user, [f"{resource}.read", f"{resource}.update"], unit)
    for scope in (unit, other_unit):
        obj = SimpleNamespace(unit_id=scope.pk, state="DRAFT")
        if model_name == "ContinuityExercise":
            obj = SimpleNamespace(plan=obj)
        assert model_admin.has_view_permission(request, obj) == (scope == unit)
        assert model_admin.has_change_permission(request, obj) == (scope == unit)
        assert not model_admin.has_add_permission(request, obj)
        assert not model_admin.has_delete_permission(request, obj)


@pytest.mark.django_db
@pytest.mark.parametrize("model_name", ["GovernanceRisk", "GovernanceDecision"])
def test_admin_only_inspects_service_managed_governance_records(grant, user_factory, unit, model_name):
    from types import SimpleNamespace

    from django.apps import apps

    user = user_factory(role=None)
    grant(user, [f"governance.strategy.{action}" for action in ("read", "create", "update", "delete")], unit)
    request = RequestFactory().get("/")
    request.user = user
    model_admin = admin.site._registry[apps.get_model("governance", model_name)]
    obj = SimpleNamespace(unit_id=unit.pk)
    assert model_admin.has_view_permission(request, obj)
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request, obj)
    assert not model_admin.has_delete_permission(request, obj)


@pytest.mark.django_db
@pytest.mark.parametrize("global_access", [True, False])
def test_institutional_objectives_are_common_to_document_readers(grant, user_factory, unit, global_access):
    from governance.forms import PerformanceIndicatorForm
    from governance.management_views.common import _limit_linked_choices
    from governance.models import GuidingDocument, GuidingDocumentKind, InstitutionalObjective

    owner = user_factory(role=None)
    grant(
        owner,
        ["governance.guiding_documents.read", "governance.guiding_documents.create"],
    )
    document = GuidingDocument.objects.create(
        code="PEI-CHOICE",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=owner,
    )
    objective = InstitutionalObjective.objects.create(document=document, code="OEI-01")
    user = user_factory(role=None)
    grant(user, ["governance.guiding_documents.read"], None if global_access else unit)
    outsider = user_factory(role=None)
    grant(outsider, ["governance.indicators.read"], unit)
    request = RequestFactory().get("/")
    for reader, expected in [(user, [objective]), (outsider, [])]:
        request.user = reader
        form = PerformanceIndicatorForm()
        _limit_linked_choices(form, request)
        field = form.fields["institutional_objective"]
        assert list(field.queryset) == expected
        if expected:
            assert field.clean(str(objective.pk)) == objective
        else:
            with pytest.raises(ValidationError):
                field.clean(str(objective.pk))


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["create", "update"])
def test_page_create_and_update_are_independent(client, grant, user_factory, action):
    from governance.models import InstitutionalPage

    user = user_factory(role=None)
    grant(user, ["publication.pages.read", f"publication.pages.{action}"])
    existing = InstitutionalPage.objects.create(title="Existing", slug="existing", body="Original")
    client.force_login(user)
    data = {"title": "New", "slug": "new", "body": "Content", "navigation_order": 100, "active": "on"}
    created = client.post(reverse("management:page-create"), data)
    assert created.status_code == (302 if action == "create" else 403)
    assert InstitutionalPage.objects.filter(slug="new").exists() == (action == "create")
    data.update(title="Edited", slug=existing.slug)
    updated = client.post(reverse("management:page-edit", args=[existing.pk]), data)
    assert updated.status_code == (302 if action == "update" else 403)
    existing.refresh_from_db()
    assert existing.title == ("Edited" if action == "update" else "Existing")


@pytest.mark.django_db
@pytest.mark.parametrize(("operation", "outcome"), [("cancel", "CANCELLED"), ("replan", "RETURNED")])
def test_change_api_execute_permission_is_independent_of_update(
    client, grant, user_factory, unit, operation, outcome
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role
    from governance.models import ChangeAssessment, ChangeStatus, ReferenceValue, ReferenceValueKind
    from tests.support.governance_oversight import join_change_board

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = user_factory(role=None)
    grant(executor, ["governance.changes.read", "governance.changes.execute"], unit)
    updater = user_factory(role=None)
    grant(updater, ["governance.changes.read", "governance.changes.update"], unit)
    target = Application.objects.create(name="Application", unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-GRANULAR",
        title="Permission test",
        description="Permission test",
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=author,
        requester=author,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(target.topology_node)
    join_change_board(unit, reviewer)
    url = f"/api/v1/management/changes/{change.pk}/submit/"
    client.force_login(updater)
    assert client.post(url, {"reviewer": reviewer.pk}).status_code == 403
    client.force_login(executor)
    result = client.post(url, {"reviewer": reviewer.pk})
    assert result.status_code == 200, result.content
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED

    client.force_login(reviewer)
    approved = client.post(f"/api/v1/management/changes/{change.pk}/approve/", {"notes": "Approved"})
    assert approved.status_code == 200, approved.content
    url = f"/api/v1/management/changes/{change.pk}/{operation}/"
    client.force_login(updater)
    assert client.post(url, {"reason": "Changed schedule"}).status_code == 403
    client.force_login(executor)
    result = client.post(url, {"reason": "Changed schedule"})
    assert result.status_code == 200, result.content
    change.refresh_from_db()
    assert change.status == outcome


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view_name", "operation", "resource", "action", "unrelated_action"),
    [
        ("GuidingDocumentRevisionViewSet", "submit", "governance.guiding_documents", "publish", "update"),
        ("ContinuityExerciseViewSet", "complete", "governance.continuity", "execute", "update"),
        ("ContinuityExerciseViewSet", "cancel", "governance.continuity", "update", "delete"),
    ],
)
def test_workflow_api_permissions_match_service_action(
    grant, user_factory, unit, view_name, operation, resource, action, unrelated_action
):
    from governance import api

    user = user_factory(role=None)
    grant(user, [f"{resource}.read", f"{resource}.{unrelated_action}"], unit)
    request = RequestFactory().post("/")
    request.user = user
    view = getattr(api, view_name)()
    view.action = operation
    permission = api.RolePermission()
    assert not permission.has_permission(request, view)
    grant(user, [f"{resource}.read", f"{resource}.{action}"], unit)
    assert permission.has_permission(request, view)


# Consuming FileResponse sends request_finished and may close the PostgreSQL
# connection. Do not hold the whole multi-request journey in a test transaction.
@pytest.mark.django_db(transaction=True)
def test_guiding_document_download_requires_export_in_document_unit(
    client, grant, user_factory, unit, other_unit, tmp_path, settings
):
    import hashlib

    from django.core.files.uploadedfile import SimpleUploadedFile

    from compliance.models import SCFCatalogRelease
    from core.models import Role
    from governance.forms import GuidingDocumentRevisionForm
    from governance.models import GuidingDocument, GuidingDocumentRevision
    from tests.support.compliance import _passive_pdf_bytes

    settings.MEDIA_ROOT = tmp_path
    reader = user_factory(role=None)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant(reader, ["governance.guiding_documents.read", "governance.guiding_documents.export"], unit)
    grant(reader, ["governance.guiding_documents.read"], other_unit)
    release = SCFCatalogRelease.objects.create(
        version="DOWNLOAD-SCOPE", source_hash="a" * 64, source_name="SCF", imported_by=owner
    )
    document = GuidingDocument.objects.create(code="EXPORT", kind="POLICY", owner=owner, unit=other_unit)
    content = _passive_pdf_bytes()
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Scoped document",
        summary="Export scope test",
        issuer="Organization",
        reference="POL-1",
        source_kind="FILE",
        file=SimpleUploadedFile("policy.pdf", content, content_type="application/pdf"),
        size=len(content),
        source_sha256=hashlib.sha256(content).hexdigest(),
        catalog_release=release,
        created_by=owner,
    )
    client.force_login(reader)
    detail_url = reverse("guidingdocumentrevision-detail", args=[revision.pk])
    url = reverse("guidingdocumentrevision-download", args=[revision.pk])
    form_url = reverse("management:guiding-document-revision-download", args=[revision.pk])
    # A storage URL can be a bearer-authenticated S3 URL. Neither response nor
    # the existing-file widget may generate it, even for an authorized editor.
    with patch.object(revision.file.storage, "url", side_effect=AssertionError("Storage URL leaked")):
        detail = client.get(detail_url)
        assert detail.status_code == 200
        assert "file" not in detail.json()
        assert detail.json()["download_url"] == f"http://testserver{url}"
        listed = client.get(reverse("guidingdocumentrevision-list"))
        assert listed.status_code == 200
        row = next(row for row in listed.json()["results"] if row["id"] == str(revision.pk))
        assert "file" not in row
        assert row["download_url"] == detail.json()["download_url"]
        widget = str(GuidingDocumentRevisionForm(instance=revision)["file"])
        assert f'href="{form_url}"' in widget
        assert revision.file.name in widget
        assert 'name="file-clear"' in widget
    assert client.get(url).status_code == 403
    assert client.get(form_url).status_code == 403
    grant(reader, ["governance.guiding_documents.read", "governance.guiding_documents.export"], other_unit)
    for download_url in (url, form_url):
        downloaded = client.get(download_url)
        assert downloaded.status_code == 200
        assert b"".join(downloaded.streaming_content) == content
        downloaded.close()
    with revision.file.open("wb") as stored:
        stored.write(b"tampered")
    assert client.get(url).status_code == 409
    assert client.get(form_url).status_code == 409


@pytest.mark.django_db(transaction=True)
def test_approved_guiding_document_revision_downloads_for_readers_but_draft_does_not(
    client, grant, user_factory, unit, tmp_path, settings
):
    import hashlib

    from django.core.files.uploadedfile import SimpleUploadedFile

    from compliance.models import SCFCatalogRelease
    from core.models import Role
    from governance.models import GuidingDocument, GuidingDocumentRevision
    from tests.support.compliance import _passive_pdf_bytes

    settings.MEDIA_ROOT = tmp_path
    reader = user_factory(role=None)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant(reader, ["governance.guiding_documents.read"], unit)
    release = SCFCatalogRelease.objects.create(
        version="READER-DL", source_hash="b" * 64, source_name="SCF", imported_by=owner
    )
    document = GuidingDocument.objects.create(code="READER-DL", kind="POLICY", owner=owner, unit=unit)
    content = _passive_pdf_bytes()

    def revision(number, state):
        item = GuidingDocumentRevision.objects.create(
            document=document,
            revision=number,
            title=f"Revision {number}",
            summary="Reader download test",
            issuer="Organization",
            reference=f"POL-{number}",
            source_kind="FILE",
            file=SimpleUploadedFile("policy.pdf", content, content_type="application/pdf"),
            size=len(content),
            source_sha256=hashlib.sha256(content).hexdigest(),
            catalog_release=release,
            created_by=owner,
        )
        GuidingDocumentRevision.objects.filter(pk=item.pk).update(state=state)
        return item

    approved = revision(1, "APPROVED")
    draft = revision(2, "DRAFT")
    client.force_login(reader)
    for item, status in ((approved, 200), (draft, 403)):
        form_url = reverse("management:guiding-document-revision-download", args=[item.pk])
        response = client.get(form_url)
        assert response.status_code == status
        if status == 200:
            response.close()
    detail = client.get(reverse("management:guiding-document-detail", args=[document.pk]))
    assert detail.context["downloadable_revisions"] == {approved.pk}
    html = detail.content.decode()
    assert reverse("management:guiding-document-revision-download", args=[approved.pk]) in html
    assert reverse("management:guiding-document-revision-download", args=[draft.pk]) not in html


@pytest.mark.django_db
def test_planning_api_crud_permissions_are_independent(client, grant, user_factory, unit):
    from core.models import Role
    from governance.models import PlanningFoundationRevision, PlanningPrinciple
    from tests.support.planning import _cycle

    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    cycle = _cycle(mode="CONSOLIDATED", manager=actor, approver=approver, unit=unit)
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional goals through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Workshops",
        organizational_strategies="Public value",
        work_plan="Prepare the plan",
        created_by=actor,
        work_start=date(2026, 1, 1),
        work_end=date(2026, 12, 31),
    )
    RoleAssignment.objects.filter(user=actor).delete()
    role = grant(actor, ["governance.planning.read", "governance.planning.update"], unit)
    client.force_login(actor)
    url = "/api/v1/management/planning/principles/"
    data = {"foundation": str(foundation.pk), "code": "NEW", "title": "New", "description": "Principle"}
    assert client.post(url, data).status_code == 403
    assert not PlanningPrinciple.objects.filter(foundation=foundation).exists()

    role.capabilities.set(["governance.planning.read", "governance.planning.create"])
    created = client.post(url, data)
    assert created.status_code == 201, created.content
    detail_url = f"{url}{created.json()['id']}/"
    assert client.patch(detail_url, {"title": "Changed"}, content_type="application/json").status_code == 403
    assert client.delete(detail_url).status_code == 403

    role.capabilities.set(["governance.planning.read", "governance.planning.update"])
    assert client.patch(detail_url, {"title": "Changed"}, content_type="application/json").status_code == 200
    assert client.delete(detail_url).status_code == 403
    assert PlanningPrinciple.objects.filter(pk=created.json()["id"], title="Changed").exists()

    role.capabilities.set(["governance.planning.read", "governance.planning.delete"])
    assert client.delete(detail_url).status_code == 204
    assert not PlanningPrinciple.objects.filter(pk=created.json()["id"]).exists()


def _admin_request(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


def _contract(unit, number="ADM-1"):
    from governance.models import Contract, Supplier

    supplier = Supplier.objects.create(legal_name=f"Supplier {number}")
    return Contract.objects.create(number=number, year=2026, object="Object", supplier=supplier, unit=unit)


def _bulk_delete(client, name, *pks):
    return client.post(
        reverse(f"admin:governance_{name}_changelist"),
        {"action": "delete_selected", "_selected_action": [str(pk) for pk in pks], "post": "yes"},
    )


def _editable(model_admin, request, obj=None):
    return set(model_admin.get_fields(request, obj)) - set(model_admin.get_readonly_fields(request, obj))


@pytest.mark.django_db
def test_admin_cannot_bulk_delete_ledger_entries_or_contracts(client, user_factory, unit):
    from governance.models import Contract, FinancialEntry

    contract = _contract(unit)
    entry = FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: immutable ledger deletion scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        reference="NE-1",
        occurred_on=date(2026, 3, 1),
        amount=10,
        fiscal_year=2026,
    )
    staff = staff_user(user_factory, unit)
    request = _admin_request(staff)
    for model in (FinancialEntry, Contract):
        model_admin = admin.site._registry[model]
        assert not model_admin.has_delete_permission(request)
        assert "delete_selected" not in model_admin.get_actions(request)
    client.force_login(staff)
    _bulk_delete(client, "financialentry", entry.pk)
    _bulk_delete(client, "contract", contract.pk)
    assert FinancialEntry.objects.filter(pk=entry.pk).exists()
    assert Contract.objects.filter(pk=contract.pk).exists()


@pytest.mark.django_db
def test_admin_does_not_edit_the_workflow_fields_of_evaluations_and_measurements(user_factory, unit):
    from governance.models import Supplier, SupplierEvaluation

    staff = staff_user(user_factory, unit)
    request = _admin_request(staff)
    supplier = Supplier.objects.create(legal_name="Evaluated")
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        evaluator=staff,
        quality_score=5,
        timeliness_score=5,
        support_score=5,
        compliance_score=5,
        findings="Self written",
    )
    workflow = {
        "state",
        "reviewer",
        "submitted_by",
        "approved_by",
        "approved_at",
        "returned_by",
        "returned_at",
    }
    evaluation_admin = admin.site._registry[SupplierEvaluation]
    assert not workflow & _editable(evaluation_admin, request, evaluation)
    assert not {"evaluator", "action_completed_at", "action_completed_by"} & _editable(
        evaluation_admin, request, evaluation
    )
    assert not workflow & _editable(evaluation_admin, request)
    assert "evaluator" in _editable(evaluation_admin, request)
    measurement_admin = admin.site._registry[IndicatorMeasurement]
    assert not workflow & _editable(measurement_admin, request, IndicatorMeasurement())
    assert "measured_by" not in _editable(measurement_admin, request, IndicatorMeasurement(pk=1))
    assert "measured_by" in _editable(measurement_admin, request)


@pytest.mark.django_db
def test_admin_does_not_edit_the_workflow_fields_of_publications(user_factory, unit):
    from governance.models import Publication

    request = _admin_request(staff_user(user_factory, unit, "EDITOR"))
    editable = _editable(admin.site._registry[Publication], request)
    assert (
        not {
            "state",
            "reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
            "returned_payload",
            "withdrawn_by",
            "withdrawn_at",
            "withdraw_reason",
            "resource_id",
            "resource_type",
            "slug",
        }
        & editable
    )


@pytest.mark.django_db
def test_admin_review_is_read_only_and_undeletable_outside_draft_and_returned(client, user_factory, unit):
    from governance.models import ContractPerformanceReview, MeasurementState

    staff = staff_user(user_factory, unit)
    contract = _contract(unit)
    request = _admin_request(staff)
    review_admin = admin.site._registry[ContractPerformanceReview]
    reviews = {}
    for state in MeasurementState.values:
        reviews[state] = ContractPerformanceReview.objects.create(
            contract=contract,
            kind="ON_DEMAND",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            prepared_by=staff,
            summary="Summary",
            gross_amount=100,
        )
        ContractPerformanceReview.objects.filter(pk=reviews[state].pk).update(state=state)
        reviews[state].refresh_from_db()
    open_states = {"DRAFT", "RETURNED"}
    for state, review in reviews.items():
        assert review_admin.has_change_permission(request, review) == (state in open_states)
        assert review_admin.has_delete_permission(request, review) == (state in open_states)
    assert "prepared_by" not in _editable(review_admin, request, reviews["DRAFT"])
    client.force_login(staff)
    for review in (reviews["REVIEW"], reviews["DRAFT"]):
        url = reverse("admin:governance_contractperformancereview_change", args=[review.pk])
        assert client.get(url).status_code == 200
    _bulk_delete(client, "contractperformancereview", reviews["REVIEW"].pk, reviews["APPROVED"].pk)
    assert (
        ContractPerformanceReview.objects.filter(
            pk__in=[reviews["REVIEW"].pk, reviews["APPROVED"].pk]
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_admin_adding_an_entry_without_a_contract_is_a_form_error(client, user_factory, unit):
    from governance.models import BudgetAppropriation, FinancialEntry, Supplier

    appropriation = BudgetAppropriation.objects.create(
        fiscal_year=2026, unit=unit, code="IT-ADM", name="IT", initial_amount=1000
    )
    actor = staff_user(user_factory, unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)
    response = client.post(
        reverse("admin:governance_financialentry_add"),
        {
            "supplier": str(Supplier.objects.create(legal_name="Direct").pk),
            "appropriation": str(appropriation.pk),
            "description": "Licences",
            "entry_type": "COMMITMENT",
            "reference": "NE-DIRECT",
            "occurred_on": "2026-03-01",
            "amount": "10",
            "fiscal_year": "2026",
            "process_reference": "",
            "notes": "",
        },
    )
    assert response.status_code == 200
    assert "contract" in response.context["adminform"].form.errors
    assert not FinancialEntry.objects.exists()


@pytest.mark.django_db
def test_admin_only_views_a_closed_contract_and_its_records(user_factory, unit):
    from governance.models import (
        Contract,
        ContractAssignment,
        ContractInstrument,
        ContractObligation,
        ContractPerformanceReview,
        ContractStatus,
    )

    contract = _contract(unit)
    instrument = ContractInstrument.objects.create(
        contract=contract, instrument_type="ORIGINAL", start_date=date(2026, 1, 1), value=1000
    )
    assignment = ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Manager")
    obligation = ContractObligation.objects.create(
        contract=contract, title="Report", description="Monthly report", due_date=date(2026, 12, 31)
    )
    staff = staff_user(user_factory, unit)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        prepared_by=staff,
        summary="Draft review.",
        gross_amount=1000,
        recommendation="ACCEPT",
    )
    request = _admin_request(staff)
    contract_admin = admin.site._registry[Contract]
    child_admins = {
        item: admin.site._registry[type(item)] for item in (instrument, assignment, obligation, review)
    }
    inlines = [inline(Contract, admin.site) for inline in contract_admin.inlines]
    assert contract_admin.has_change_permission(request, contract)
    assert all(inline.has_add_permission(request, contract) for inline in inlines)
    assert all(model_admin.has_change_permission(request, item) for item, model_admin in child_admins.items())

    Contract.objects.filter(pk=contract.pk).update(status=ContractStatus.CLOSED, active=False)
    contract.refresh_from_db()
    instrument.refresh_from_db()
    assignment.refresh_from_db()
    obligation.refresh_from_db()
    review.refresh_from_db()
    assert contract_admin.has_view_permission(request, contract)
    assert not contract_admin.has_change_permission(request, contract)
    for inline in inlines:
        assert inline.has_view_permission(request, contract)
        assert not inline.has_add_permission(request, contract)
        assert not inline.has_change_permission(request, contract)
        assert not inline.has_delete_permission(request, contract)
    for item, model_admin in child_admins.items():
        assert model_admin.has_view_permission(request, item)
        assert not model_admin.has_change_permission(request, item)
        assert not model_admin.has_delete_permission(request, item)
    # Saving straight through the admin is refused as well: an addendum and a rewritten contract.
    addendum = ContractInstrument(contract=contract, instrument_type="ADDENDUM", sequence=1, value=9999)
    with pytest.raises(PermissionDenied, match="A closed contract is read-only"):
        child_admins[instrument].save_model(request, addendum, None, False)
    contract.object = "Rewritten by admin"
    with pytest.raises(PermissionDenied, match="A closed contract is read-only"):
        contract_admin.save_model(request, contract, None, True)
    # Nor does a new monitoring record reach it.
    new_review = ContractPerformanceReview(
        contract=contract,
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        prepared_by=staff,
        summary="Added through the admin.",
        gross_amount=1000,
        recommendation="ACCEPT",
    )
    with pytest.raises(PermissionDenied, match="A closed contract is read-only"):
        child_admins[review].save_model(request, new_review, None, False)
    assert list(ContractPerformanceReview.objects.filter(contract=contract)) == [review]
    contract.refresh_from_db()
    assert contract.object == "Object"
    assert list(contract.instruments.values_list("instrument_type", flat=True)) == ["ORIGINAL"]


@pytest.mark.django_db
def test_admin_cannot_add_a_publication_the_publication_flow_has_not_prepared(user_factory):
    from core.models import Role
    from governance.models import Publication

    request = RequestFactory().get("/")
    request.user = user_factory(role=Role.EDITOR)
    publications = admin.site._registry[Publication]
    # The editor changes publications here, but creates them only through the publication flow.
    assert publications.has_change_permission(request)
    assert not publications.has_add_permission(request)
