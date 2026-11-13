from __future__ import annotations

import hashlib
import warnings
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.paginator import UnorderedObjectListWarning
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    JobPosition,
    JobPositionKind,
    ModuleConfiguration,
    Role,
    RoleAssignment,
)
from governance import bpm_views
from governance import models as m
from governance.architecture_api import (
    PlanningOperationalHandoverViewSet,
    PlanningProcurementAllocationViewSet,
    PlanningSolutionAssessmentViewSet,
)
from governance.finance_api import DirectEntrySerializer, FinancialForecastSerializer
from governance.grc_api import GRCReportSerializer
from governance.pdca_api import (
    PlanningAnnexViewSet,
    PlanningAuthorizationViewSet,
    PlanningImprovementViewSet,
    PlanningProposalViewSet,
    PlanningReviewViewSet,
)
from governance.serializers import ValidatedModelSerializer
from governance.services import architecture as arch
from governance.services import bpms_engine as engine
from governance.services import process_monitoring, releases
from governance.services.contracts import scoped_suppliers
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_document_revision,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_document_revision,
)
from governance.services.publication import (
    approve,
    can_prepare_resource,
    can_see_publication_drafts,
    prepare_draft,
    publication_unit_ids,
    resource_payload,
    scoped_publications,
    submit_for_review,
)
from tests.support.architecture import architect as _fixture_architect
from tests.support.architecture import element as make_arch_element
from tests.support.bpm import actors as _fixture_bpm_actors
from tests.support.bpm import process as _fixture_bpm_process
from tests.support.grc_governance import _catalog, _draft_revision
from tests.support.it_processes import make_process
from tests.support.planning import _blank_pdf, _cycle
from tests.support.process_monitoring import context as _fixture_monitoring_context
from tests.support.process_monitoring import measure
from tests.support.project_processes import world as _fixture_project_world
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer

architect = _fixture_architect
actors = _fixture_bpm_actors
process = _fixture_bpm_process
monitoring_context = _fixture_monitoring_context
project_world = _fixture_project_world
release_actor = _fixture_release_actor
release_reviewer = _fixture_release_reviewer

pytestmark = pytest.mark.django_db


def _grant_custom_role(user_factory, code: str, capability_codes: list[str], *, unit=None):
    user = user_factory(role=None)
    role, _ = AccessRole.objects.get_or_create(code=code, defaults={"name": code})
    role.capabilities.set(Capability.objects.filter(code__in=capability_codes))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


def _make_global_operator(user_factory, code: str = "ALL_CAPS_OP"):
    user = user_factory(role=None)
    role, _ = AccessRole.objects.get_or_create(code=code, defaults={"name": code})
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    return user


def _error_detail(res):
    data = res.data
    return data["error"]["detail"] if isinstance(data, dict) and "error" in data else data


def _make_approved_guiding_document(unit, author, reviewer, *, code="DIR-01", visibility=None):
    release, control = _catalog(author, suffix=f"t2b-{code.lower()}")
    doc = m.GuidingDocument.objects.create(
        code=code,
        kind=m.GuidingDocumentKind.POLICY,
        unit=unit,
        owner=author,
        visibility=visibility or m.GuidingDocumentVisibility.INTERNAL,
    )
    rev = _draft_revision(doc, release, control, author, number=1, title=f"Document {code} v1")
    submit_guiding_document_revision(rev, author, reviewer)
    approve_guiding_document_revision(rev, reviewer)
    rev.refresh_from_db()
    return doc, rev, release, control


def _attach_approved_plan_artifact(plan: m.ICTPlan, *, author, marker: bytes = b"v1"):
    today = timezone.localdate()
    start_date = today - timedelta(days=30)
    end_date = today + timedelta(days=365 * 4)
    next_review = today + timedelta(days=180)
    strategic_rev = None
    if plan.kind == m.ICTPlanKind.TACTICAL:
        strategic_plan = plan.cycle.plans.filter(kind=m.ICTPlanKind.STRATEGIC).first()
        if strategic_plan is not None:
            if (
                not strategic_plan.current_revision_id
                or strategic_plan.current_revision.state != m.ICTPlanRevisionState.APPROVED
            ):
                _attach_approved_plan_artifact(strategic_plan, author=author, marker=b"STRAT-BASE")
                strategic_plan.refresh_from_db()
            strategic_rev = strategic_plan.current_revision
            start_date = strategic_rev.start_date
            end_date = strategic_rev.end_date
            next_review = strategic_rev.next_review

    plan.revisions.exclude(
        state__in=[m.ICTPlanRevisionState.SUPERSEDED, m.ICTPlanRevisionState.DISCARDED]
    ).update(state=m.ICTPlanRevisionState.SUPERSEDED)
    next_num = (plan.revisions.order_by("-revision").values_list("revision", flat=True).first() or 0) + 1
    revision = m.ICTPlanRevision.objects.create(
        plan=plan,
        origin=m.ICTPlanOrigin.LEGACY,
        foundation=None,
        strategic_plan_revision=strategic_rev,
        revision=next_num,
        semver=f"{next_num}.0.0",
        start_date=start_date,
        end_date=end_date,
        next_review=next_review,
        state=m.ICTPlanRevisionState.APPROVED,
        presentation=f"Presentation ({marker.decode()})",
        introduction=f"Introduction ({marker.decode()})",
        created_by=author,
        approved_by=author,
        approved_at=timezone.now(),
    )
    m.ICTPlan.objects.filter(pk=plan.pk).update(current_revision=revision)
    plan.refresh_from_db()

    raw_pdf = _blank_pdf("plan.pdf").read() + b"\n%" + marker + b"\n"
    filename = f"plan-{marker.decode().lower()}.pdf"
    artifact = m.PlanningArtifact.objects.create(
        plan_revision=revision,
        kind=m.PlanningArtifactKind.GENERATED_PUBLIC,
        state=m.PlanningArtifactState.READY,
        file=ContentFile(raw_pdf, name=filename),
        filename=filename,
        size=len(raw_pdf),
        sha256=hashlib.sha256(raw_pdf).hexdigest(),
        generated_at=timezone.now(),
        uploaded_by=author,
    )
    return revision, artifact


# ---------------------------------------------------------------------------
# T-03b: Deterministic Pagination Ordering Ending in "pk"
# ---------------------------------------------------------------------------


def test_t03b_pdca_and_architecture_planning_viewsets_order_deterministically_by_pk(user_factory):
    operator = _make_global_operator(user_factory, "T03B_API_OP")
    api = APIClient()
    api.force_authenticate(operator)

    factory = APIRequestFactory()
    for viewset_cls in (
        PlanningAnnexViewSet,
        PlanningProposalViewSet,
        PlanningAuthorizationViewSet,
        PlanningReviewViewSet,
        PlanningImprovementViewSet,
        PlanningSolutionAssessmentViewSet,
        PlanningProcurementAllocationViewSet,
        PlanningOperationalHandoverViewSet,
    ):
        req = factory.get("/")
        req.user = operator
        req.query_params = req.GET
        view = viewset_cls()
        view.request = req
        view.action = "list"
        view.format_kwarg = None
        qs = view.get_queryset()
        assert qs.query.order_by, f"{viewset_cls.__name__} has unordered queryset"
        assert qs.query.order_by[-1] in {"pk", "-pk", "id", "-id"}, (
            f"{viewset_cls.__name__} ordering {qs.query.order_by} must end with pk"
        )

    with warnings.catch_warnings():
        warnings.simplefilter("error", UnorderedObjectListWarning)
        for route in (
            "planningannex-list",
            "planningimprovementproposal-list",
            "planningexecutionauthorization-list",
            "planningmanagementreview-list",
            "planningimprovement-list",
            "planning-solution-assessments-list",
            "planning-procurement-allocations-list",
            "planning-operational-handovers-list",
        ):
            res = api.get(reverse(route))
            assert res.status_code == 200, (route, res.content)


def test_t03b_settings_unit_and_job_position_lists_order_deterministically(client, user_factory, unit, other_unit):
    admin = _make_global_operator(user_factory, "T03B_SETTINGS_OP")
    JobPosition.objects.create(kind=JobPositionKind.CAREER, code="JP-1", name="Analyst")
    JobPosition.objects.create(kind=JobPositionKind.CAREER, code="JP-2", name="Analyst")
    client.force_login(admin)

    with warnings.catch_warnings():
        warnings.simplefilter("error", UnorderedObjectListWarning)
        for url, params in (
            (reverse("management:unit-list"), {}),
            (reverse("management:unit-list"), {"sort": "name"}),
            (reverse("management:unit-list"), {"sort": "-code"}),
            (reverse("management:job-position-list"), {}),
        ):
            res = client.get(url, params)
            assert res.status_code == 200
            order_by = res.context["page"].paginator.object_list.query.order_by
            assert order_by and order_by[-1] in {"pk", "-pk", "id", "-id"}


# ---------------------------------------------------------------------------
# G-05: Plan Preview Republication Draft Leak & Plan Unit Scope Resolution
# ---------------------------------------------------------------------------


def test_g05_plan_preview_download_gates_draft_payload_behind_can_see_publication_drafts(
    client, user_factory, unit
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    editor = user_factory(role=Role.EDITOR)
    RoleAssignment.objects.create(user=editor, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    publisher = user_factory(role=Role.PUBLISHER)
    non_author_exporter = _grant_custom_role(
        user_factory,
        "PUB_EXPORT_ONLY",
        [
            "publication.content.read",
            "publication.content.export",
        ],
    )

    cycle = _cycle(mode=m.PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="G05A")
    plan = cycle.plans.get(kind=m.ICTPlanKind.STRATEGIC)
    _rev1, _art1 = _attach_approved_plan_artifact(plan, author=manager, marker=b"PUBLIC-V1")

    pub = prepare_draft(plan, editor)
    url = reverse("management:publication-plan-preview-download", args=[pub.pk])

    # While unsubmitted in DRAFT (never published), non-author exporter cannot see or download draft PDF.
    client.force_login(non_author_exporter)
    assert client.get(url).status_code in {403, 404}

    # Editorial reviewer with export + draft visibility sees draft PDF.
    client.force_login(publisher)
    res_reviewer = client.get(url)
    assert res_reviewer.status_code == 200
    assert b"%PUBLIC-V1" in b"".join(res_reviewer.streaming_content)

    # Publish v1.
    submit_for_review(pub, editor, publisher)
    approve(pub, publisher)

    # Supersede v1, attach rev2 with secret draft marker, and prepare unsubmitted republication draft.
    _rev2, art2 = _attach_approved_plan_artifact(plan, author=manager, marker=b"SECRET-V2-DRAFT")

    pub = prepare_draft(plan, editor)
    assert pub.state == m.PublicationState.DRAFT
    assert pub.draft_payload["artifact_id"] == str(art2.pk)
    assert not can_see_publication_drafts(non_author_exporter, pub)
    assert can_see_publication_drafts(publisher, pub)

    # Non-author exporter receives the PUBLISHED snapshot PDF (v1), never the unsubmitted draft PDF (v2).
    client.force_login(non_author_exporter)
    res_public = client.get(url)
    assert res_public.status_code == 200
    public_bytes = b"".join(res_public.streaming_content)
    assert b"%PUBLIC-V1" in public_bytes
    assert b"%SECRET-V2-DRAFT" not in public_bytes

    # Editorial reviewer with draft visibility receives the updated draft PDF (v2).
    client.force_login(publisher)
    res_draft = client.get(url)
    assert res_draft.status_code == 200
    assert b"%SECRET-V2-DRAFT" in b"".join(res_draft.streaming_content)


def test_g05_plan_publication_unit_scoping_for_tactical_and_selected_units(user_factory, unit, other_unit):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    unit_a_editor = user_factory(role=Role.EDITOR, unit=unit)
    unit_a_publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    unit_b_editor = user_factory(role=Role.EDITOR, unit=other_unit)
    unit_b_publisher = user_factory(role=Role.PUBLISHER, unit=other_unit)
    for actor, target_unit in ((unit_a_editor, unit), (unit_b_editor, other_unit)):
        RoleAssignment.objects.create(user=actor, role_id=Role.GOVERNANCE_MANAGER, unit=target_unit)

    inst_cycle = _cycle(
        mode=m.PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        suffix="G05B",
    )
    tactical_b = m.ICTPlan.objects.create(
        cycle=inst_cycle,
        kind=m.ICTPlanKind.TACTICAL,
        unit=other_unit,
        code=f"PDT-B-{uuid4().hex[:4].upper()}",
        title="Unit B Tactical Plan",
    )
    _attach_approved_plan_artifact(tactical_b, author=manager, marker=b"TACTICAL-B")

    assert not can_prepare_resource(unit_a_editor, tactical_b)
    assert can_prepare_resource(unit_b_editor, tactical_b)
    with pytest.raises(PermissionDenied):
        prepare_draft(tactical_b, unit_a_editor)

    pub_tactical = prepare_draft(tactical_b, unit_b_editor)
    assert publication_unit_ids([pub_tactical])[pub_tactical.pk] == str(other_unit.pk)
    assert not scoped_publications(unit_a_editor).filter(pk=pub_tactical.pk).exists()
    assert not scoped_publications(unit_a_publisher).filter(pk=pub_tactical.pk).exists()
    assert not can_see_publication_drafts(unit_a_editor, pub_tactical)
    assert scoped_publications(unit_b_editor).filter(pk=pub_tactical.pk).exists()

    with pytest.raises(ValidationError):
        submit_for_review(pub_tactical, unit_b_editor, unit_a_publisher)
    submit_for_review(pub_tactical, unit_b_editor, unit_b_publisher)
    with pytest.raises(PermissionDenied):
        approve(pub_tactical, unit_a_publisher)
    snapshot = approve(pub_tactical, unit_b_publisher)
    assert snapshot.publication_id == pub_tactical.pk

    # SELECTED_UNITS strategic plan covering only other_unit
    selected_cycle = _cycle(
        mode=m.PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        units=[other_unit],
        suffix="G05C",
    )
    selected_plan = selected_cycle.plans.get(kind=m.ICTPlanKind.STRATEGIC)
    _attach_approved_plan_artifact(selected_plan, author=manager, marker=b"SELECTED-B")

    assert not can_prepare_resource(unit_a_editor, selected_plan)
    assert can_prepare_resource(unit_b_editor, selected_plan)
    pub_selected = prepare_draft(selected_plan, unit_b_editor)
    assert publication_unit_ids([pub_selected])[pub_selected.pk] == str(other_unit.pk)
    assert not scoped_publications(unit_a_editor).filter(pk=pub_selected.pk).exists()
    submit_for_review(pub_selected, unit_b_editor, unit_b_publisher)
    approve(pub_selected, unit_b_publisher)


# ---------------------------------------------------------------------------
# G-06: Architecture Snapshot Capture Draft & Partial-Scope Guards
# ---------------------------------------------------------------------------


def test_g06_architecture_capture_blocks_invisible_drafts_and_incomplete_visibility(
    architect, unit, other_unit, user_factory
):
    doc_author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    doc_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    _foreign_doc, foreign_rev, _rel, _ctrl = _make_approved_guiding_document(
        other_unit,
        doc_author,
        doc_reviewer,
        code="FOREIGN-ARCH-DOC",
        visibility=m.GuidingDocumentVisibility.INTERNAL,
    )

    # Full architect has guiding-document visibility in other_unit as well.
    RoleAssignment.objects.create(user=architect, role_id=Role.GOVERNANCE_MANAGER, unit=other_unit)
    open_el = make_arch_element(architect, unit, code="OPEN-EL")
    arch.verify(architect, open_el, "Verified open element")

    hidden_el = make_arch_element(
        architect,
        unit,
        code="HIDDEN-EL",
        kind="PRINCIPLE",
        guiding_revision=foreign_rev,
    )
    assert hidden_el.state == "DRAFT"

    # Narrow architect has ONLY architecture capabilities in unit (cannot read foreign_rev in other_unit).
    arch_codes = [
        *granular_codes_for_capability("governance.architecture.manage"),
        *granular_codes_for_capability("governance.architecture.review"),
    ]
    narrow_architect = _grant_custom_role(user_factory, "NARROW_ARCH", arch_codes, unit=unit)
    assert not arch.visible(narrow_architect, m.ArchitectureElement).filter(pk=hidden_el.pk).exists()

    # 1. Hidden element is still DRAFT -> narrow_architect gets PermissionDenied (no draft-state oracle),
    #    while full architect (who has visibility) gets ValidationError until hidden_el is verified.
    with pytest.raises(PermissionDenied):
        arch.capture(narrow_architect, unit, "Truncated baseline attempt")
    with pytest.raises(ValidationError):
        arch.capture(architect, unit, "Unverified element attempt")

    # 2. Verify hidden_el so no drafts remain -> narrow_architect still lacks full unit visibility -> PermissionDenied.
    arch.verify(architect, hidden_el, "Verified restricted element")
    with pytest.raises(PermissionDenied):
        arch.capture(narrow_architect, unit, "Incomplete visibility attempt")

    # 3. Full architect with visibility over all unit elements captures cleanly (even alongside a RETIRED element
    #    whose linked canonical service changed after retirement).
    retired_svc = m.Service.objects.create(
        name="Initial Retired Service",
        service_type="BUSINESS",
        unit=unit,
        owner=architect,
        description="Original",
    )
    retired_node = m.TopologyNode.objects.get(service=retired_svc)
    retired_el = make_arch_element(
        architect, unit, code="RET-EL", kind="RESOURCE", resource=retired_node
    )
    arch.verify(architect, retired_el, "Verified before retirement")
    m.ArchitectureElement.objects.filter(pk=retired_el.pk).update(state="RETIRED")
    retired_svc.name = "Changed After Retirement"
    retired_svc.save(update_fields=["name", "updated_at"])

    snapshot = arch.capture(architect, unit, "Complete official baseline")
    assert len(snapshot.content["elements"]) == 3


# ---------------------------------------------------------------------------
# G-07: Release Version Creation Guiding Document / SemVer Validation
# ---------------------------------------------------------------------------


def test_g07_version_create_validates_guiding_document_and_revision_cleanly(
    release_actor, release_reviewer, unit
):
    doc, approved_rev, rel1, ctrl1 = _make_approved_guiding_document(
        unit, release_actor, release_reviewer, code="REL-DOC-1"
    )
    _other_doc, other_rev, _rel2, _ctrl2 = _make_approved_guiding_document(
        unit, release_actor, release_reviewer, code="REL-DOC-2"
    )
    draft_rev = _draft_revision(doc, rel1, ctrl1, release_actor, number=2, title="Draft v2")
    product = m.Product.objects.create(
        name="Catalog Product",
        description="Desc",
        purpose="Purpose",
        unit=unit,
        owner=release_actor,
        expected_results="Results",
    )
    it_process = make_process(unit, release_actor)

    api = APIClient()
    api.force_authenticate(release_actor)
    url = reverse("versions-list")

    # 1. guiding_document without guiding_revision -> 400 (never 500 StopIteration)
    r1 = api.post(url, {"guiding_document": str(doc.pk), "label": "1.0.0"}, format="json")
    assert r1.status_code == 400
    assert "guiding_revision" in _error_detail(r1)

    # 2. product WITH guiding_revision -> 400 (never 500 ValueError)
    r2 = api.post(
        url,
        {"product": str(product.pk), "guiding_revision": str(approved_rev.pk), "label": "1.0.0"},
        format="json",
    )
    assert r2.status_code == 400
    assert "guiding_revision" in _error_detail(r2)

    # 3. guiding_revision from another document -> 400
    r3 = api.post(
        url,
        {"guiding_document": str(doc.pk), "guiding_revision": str(other_rev.pk), "label": "1.0.0"},
        format="json",
    )
    assert r3.status_code == 400

    # 4. unapproved guiding_revision via API -> 400
    r4 = api.post(
        url,
        {"guiding_document": str(doc.pk), "guiding_revision": str(draft_rev.pk), "label": "1.0.0"},
        format="json",
    )
    assert r4.status_code == 400

    # 5. direct process target -> 400
    r5 = api.post(url, {"process": str(it_process.pk), "label": "1.0.0"}, format="json")
    assert r5.status_code == 400

    # 6. invalid semver -> 400
    r6 = api.post(
        url,
        {"guiding_document": str(doc.pk), "guiding_revision": str(approved_rev.pk), "label": "not-semver"},
        format="json",
    )
    assert r6.status_code == 400

    # 7. service-level create_version without guiding_revision also raises ValidationError (not StopIteration)
    with pytest.raises(ValidationError):
        releases.create_version(actor=release_actor, target=doc, label="1.0.0")

    # 8. valid guiding_document + approved guiding_revision succeeds with 201
    ok = api.post(
        url,
        {
            "guiding_document": str(doc.pk),
            "guiding_revision": str(approved_rev.pk),
            "label": approved_rev.semver,
        },
        format="json",
    )
    assert ok.status_code == 201, ok.data


# ---------------------------------------------------------------------------
# G-08 & F-12: BPM Approved Measurement Filtering & Editor Catalog Entry
# ---------------------------------------------------------------------------


def test_g08_process_monitoring_and_bpm_start_ignore_unapproved_measurements(monitoring_context, client):
    author, _reviewer, proc, _indicator = monitoring_context
    draft_m = measure(monitoring_context, age=5, value="99", approved=False)
    review_m = measure(monitoring_context, age=3, value="88", approved=False)
    m.IndicatorMeasurement.objects.filter(pk=review_m.pk).update(state=m.MeasurementState.REVIEW)
    returned_m = measure(monitoring_context, age=2, value="77", approved=False)
    m.IndicatorMeasurement.objects.filter(pk=returned_m.pk).update(state=m.MeasurementState.RETURNED)

    ws = process_monitoring.workspace(author, proc)
    row = ws["monitoring_rows"][0]
    assert row["latest"] is None
    assert row["history"] == []

    client.force_login(author)
    start_base = reverse("management:bpm-start", args=[proc.pk])
    for unapproved in (draft_m, review_m, returned_m):
        assert client.get(start_base, {"measurement": str(unapproved.pk)}).status_code == 404

    approved_m = measure(monitoring_context, age=1, value="8", approved=True)
    ws_after = process_monitoring.workspace(author, proc)
    assert ws_after["monitoring_rows"][0]["latest"] == approved_m
    assert client.get(start_base, {"measurement": str(approved_m.pk)}).status_code == 200


def test_f12_bpm_editor_texts_contains_maximum_2mb_catalog_entry():
    assert "BPMN: maximum 2 MB." in bpm_views.EDITOR_TEXTS
    assert "BPMN: maximum 2 MB." in bpm_views.editor_texts()


# ---------------------------------------------------------------------------
# G-09: release_views.version_edit Approved Guiding Revision Filter & Save
# ---------------------------------------------------------------------------


def test_g09_version_edit_filters_approved_revisions_and_saves_guiding_revision(
    client, release_actor, release_reviewer, unit, monkeypatch
):
    release, control = _catalog(release_actor, suffix="t2b-edit-ver-doc")
    doc = m.GuidingDocument.objects.create(
        code="EDIT-VER-DOC",
        kind=m.GuidingDocumentKind.POLICY,
        unit=unit,
        owner=release_actor,
        visibility=m.GuidingDocumentVisibility.INTERNAL,
    )
    rev1 = _draft_revision(doc, release, control, release_actor, number=1, title="Initial Draft Title")
    version = releases.create_version(
        actor=release_actor,
        target=doc,
        label=rev1.semver,
        guiding_revision=rev1,
    )

    # Update rev1 title before approval, approve rev1, and create unapproved draft_rev2.
    rev1.title = "Approved Title v1"
    rev1.save(update_fields=["title", "updated_at"])
    submit_guiding_document_revision(rev1, release_actor, release_reviewer)
    approve_guiding_document_revision(rev1, release_reviewer)
    rev1.refresh_from_db()

    draft_rev2 = _draft_revision(doc, release, control, release_actor, number=2, title="Draft Title v2")

    client.force_login(release_actor)
    edit_url = reverse("management:release-version-edit", args=[version.pk])
    res_get = client.get(edit_url)
    assert res_get.status_code == 200
    qs_pks = set(res_get.context["form"].fields["guiding_revision"].queryset.values_list("pk", flat=True))
    assert qs_pks == {rev1.pk}
    assert draft_rev2.pk not in qs_pks

    captured_update_fields: list[list[str]] = []
    orig_save = m.ItemVersion.save

    def _spy_save(self, *args, **kwargs):
        if "update_fields" in kwargs and kwargs["update_fields"] is not None:
            captured_update_fields.append(list(kwargs["update_fields"]))
        return orig_save(self, *args, **kwargs)

    monkeypatch.setattr(m.ItemVersion, "save", _spy_save)

    res_post = client.post(
        edit_url,
        {
            "guiding_revision": str(rev1.pk),
            "notes": "Synchronized with approved rev1",
            "url": "",
        },
    )
    assert res_post.status_code == 302
    assert captured_update_fields and "guiding_revision" in captured_update_fields[-1]
    version.refresh_from_db()
    assert version.guiding_revision_id == rev1.pk
    assert version.content["title"] == "Approved Title v1"

    # Once rev2 is approved (superseding rev1) and draft_rev3 is created, editing `version` preserves its
    # bound rev1 alongside APPROVED rev2 (while excluding unapproved draft_rev3) so notes/url stay editable.
    submit_guiding_document_revision(draft_rev2, release_actor, release_reviewer)
    approve_guiding_document_revision(draft_rev2, release_reviewer)
    draft_rev3 = _draft_revision(doc, release, control, release_actor, number=3, title="Draft Title v3")

    res_get2 = client.get(edit_url)
    assert res_get2.status_code == 200
    qs_pks2 = set(res_get2.context["form"].fields["guiding_revision"].queryset.values_list("pk", flat=True))
    assert qs_pks2 == {rev1.pk, draft_rev2.pk}
    assert draft_rev3.pk not in qs_pks2

    res_post2 = client.post(
        edit_url,
        {
            "guiding_revision": str(rev1.pk),
            "notes": "Editable metadata after rev1 superseded",
            "url": "",
        },
    )
    assert res_post2.status_code == 302
    version.refresh_from_db()
    assert version.notes == "Editable metadata after rev1 superseded"

    # Creating a brand-new ItemVersion offers only APPROVED rev2 (excluding SUPERSEDED rev1 and DRAFT rev3).
    create_url = f"{reverse('management:release-version-create')}?target=guiding_document:{doc.pk}"
    res_create_get = client.get(create_url)
    assert res_create_get.status_code == 200
    create_qs_pks = set(
        res_create_get.context["form"].fields["guiding_revision"].queryset.values_list("pk", flat=True)
    )
    assert create_qs_pks == {draft_rev2.pk}


# ---------------------------------------------------------------------------
# G-10b: GRCReportSerializer Unique Scheduled Report Validation
# ---------------------------------------------------------------------------


def test_g10b_grc_report_serializer_validates_duplicate_scheduled_report_as_400(user_factory):
    assert issubclass(GRCReportSerializer, ValidatedModelSerializer)

    manager = _make_global_operator(user_factory, "GRC_REPORT_OP")
    program, _ = m.RiskManagementProgram.objects.get_or_create(code="RISCOS-TI")
    profile = m.GRCReportProfile.objects.create(
        program=program,
        kind="RISKS",
        name="Quarterly Risk Profile",
        cadence="QUARTERLY",
        recipients="Executive Board",
        columns=["event", "id", "status"],
        owner=manager,
    )
    payload = {
        "semver": "1.0.0",
        "program": str(program.pk),
        "profile": str(profile.pk),
        "kind": "RISKS",
        "cadence": "QUARTERLY",
        "period_start": "2026-01-01",
        "period_end": "2026-03-31",
        "due_date": "2026-04-15",
        "recipients": "Executive Board",
        "columns": ["event", "id", "status"],
    }

    api = APIClient()
    api.force_authenticate(manager)
    url = reverse("grc-report-list")
    first = api.post(url, payload, format="json")
    assert first.status_code == 201, first.content

    duplicate = api.post(url, payload, format="json")
    assert duplicate.status_code == 400


# ---------------------------------------------------------------------------
# G-11: Malformed UUID Query Params in user_list & integration_list
# ---------------------------------------------------------------------------


def test_g11_malformed_uuid_query_params_return_200_empty_in_settings_and_integrations(
    client, user_factory, unit
):
    admin = _make_global_operator(user_factory, "G11_ADMIN_OP")
    client.force_login(admin)

    for url, params in (
        (reverse("management:user-list"), {"unit": "not-a-uuid"}),
        (reverse("management:user-list"), {"home_unit": "not-a-uuid"}),
        (reverse("management:integration-list"), {"connection": "not-a-uuid"}),
    ):
        res = client.get(url, params)
        assert res.status_code == 200
        page_key = "page" if "page" in res.context else "batches"
        assert res.context[page_key].paginator.count == 0


# ---------------------------------------------------------------------------
# G-12: Change Assessment Topology Node Scope for CHANGES_MANAGE Without TOPOLOGY_MANAGE
# ---------------------------------------------------------------------------


def test_g12_change_manager_without_topology_role_sees_unit_topology_nodes(
    client, user_factory, unit, other_unit
):
    change_codes = list(granular_codes_for_capability(CapabilityCode.CHANGES_MANAGE))
    change_manager = _grant_custom_role(user_factory, "ONLY_CHANGES_MGR", change_codes, unit=unit)

    unit_service = m.Service.objects.create(
        name="Unit Service",
        description="Service in unit",
        service_type="TECHNICAL",
        unit=unit,
    )
    other_service = m.Service.objects.create(
        name="Other Service",
        description="Service in other unit",
        service_type="TECHNICAL",
        unit=other_unit,
    )
    unit_node = unit_service.topology_node
    other_node = other_service.topology_node

    client.force_login(change_manager)
    res_form = client.get(reverse("management:change-create"))
    assert res_form.status_code == 200
    node_qs = res_form.context["form"].fields["target_nodes"].queryset
    assert unit_node in node_qs
    assert other_node not in node_qs

    res_prefill = client.get(reverse("management:change-create"), {"topology_node": str(unit_node.pk)})
    assert res_prefill.status_code == 200
    assert res_prefill.context["form"].initial["target_nodes"] == [unit_node.pk]

    assert (
        client.get(reverse("management:change-create"), {"topology_node": str(other_node.pk)}).status_code
        == 404
    )

    change_type, _ = m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.CHANGE_TYPE,
        code="NORMAL",
        defaults={"label": "Normal", "sort_order": 1},
    )
    now = timezone.now()
    change = m.ChangeAssessment.objects.create(
        title="Patch unit service",
        description="Apply security update",
        change_type=change_type,
        operational_class="NORMAL",
        unit=unit,
        owner=change_manager,
        requester=change_manager,
        planned_start=now + timedelta(days=1),
        planned_end=now + timedelta(days=2),
        likelihood=2,
        precondition_evidence="Rollback tested",
    )
    change.target_nodes.add(unit_node)

    res_detail = client.get(
        reverse("management:change-detail", args=[change.pk]),
        {"topology_node": str(unit_node.pk)},
    )
    assert res_detail.status_code == 200
    assert res_detail.context["topology_return"].endswith(f"?root={unit_node.pk}")


# ---------------------------------------------------------------------------
# G-15b: Finance API Supplier Scoping in DirectEntrySerializer & ForecastSerializer
# ---------------------------------------------------------------------------


def test_g15b_finance_serializers_scope_supplier_by_request_user(user_factory, unit, other_unit):
    visible_supplier = m.Supplier.objects.create(
        legal_name="Unit A Supplier",
        tax_id="11222333000181",
        tax_country="BR",
    )
    m.Contract.objects.create(
        number="101",
        year=2026,
        object="Unit A Contract",
        supplier=visible_supplier,
        unit=unit,
    )
    foreign_supplier = m.Supplier.objects.create(
        legal_name="Foreign Unit Supplier",
        tax_id="22333444000162",
        tax_country="BR",
    )
    m.Contract.objects.create(
        number="202",
        year=2026,
        object="Unit B Contract",
        supplier=foreign_supplier,
        unit=other_unit,
    )

    finance_codes = [
        *granular_codes_for_capability(CapabilityCode.BUDGET_MANAGE),
        *granular_codes_for_capability(CapabilityCode.FINANCIAL_EXECUTE),
        *granular_codes_for_capability(CapabilityCode.CONTRACTS_INSPECT),
    ]
    unit_fin_user = _grant_custom_role(user_factory, "FIN_UNIT_A", finance_codes, unit=unit)

    allowed_pks = set(scoped_suppliers(unit_fin_user).values_list("pk", flat=True))
    assert visible_supplier.pk in allowed_pks
    assert foreign_supplier.pk not in allowed_pks

    factory = APIRequestFactory()
    req = factory.post("/")
    req.user = unit_fin_user

    for serializer_cls in (DirectEntrySerializer, FinancialForecastSerializer):
        ser = serializer_cls(context={"request": req})
        qs_pks = set(ser.fields["supplier"].queryset.values_list("pk", flat=True))
        assert qs_pks == allowed_pks

    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=2026,
        unit=unit,
        code="DOT-A-01",
        name="Unit A Credit",
        initial_amount=Decimal("50000.00"),
    )
    api = APIClient()
    api.force_authenticate(unit_fin_user)

    res_entry = api.post(
        reverse("finance-direct-entry-list"),
        {
            "entry_type": m.FinancialEntryType.COMMITMENT,
            "fiscal_year": 2026,
            "occurred_on": str(date(2026, 2, 1)),
            "amount": "100.00",
            "reference": "NE-01",
            "description": "Direct purchase",
            "appropriation": str(appropriation.pk),
            "supplier": str(foreign_supplier.pk),
        },
        format="json",
    )
    assert res_entry.status_code == 400
    assert "supplier" in _error_detail(res_entry)

    res_forecast = api.post(
        reverse("financialforecast-list"),
        {
            "fiscal_year": 2026,
            "appropriation": str(appropriation.pk),
            "supplier": str(foreign_supplier.pk),
            "description": "Forecast with out-of-scope supplier",
            "start_month": "2026-01-01",
            "end_month": "2026-03-01",
            "total_amount": "300.00",
        },
        format="json",
    )
    assert res_forecast.status_code == 400
    assert "supplier" in _error_detail(res_forecast)


# ---------------------------------------------------------------------------
# G-16: process_instances.project_use Module, Visibility & Update Capability
# ---------------------------------------------------------------------------


def test_g16_process_project_use_enforces_module_read_scope_and_update_capability(
    project_world, client, user_factory, other_unit
):
    w = project_world
    url = reverse("management:process-project-use", args=[w.process.pk])

    # 1. Cross-unit user cannot read w.process -> 404 (not 403)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert client.post(url, {"enable": "0"}).status_code == 404

    # 2. Owner with read-only process capability (no PROCESSES_MANAGE:update) -> 403
    read_only_owner = _grant_custom_role(
        user_factory,
        "PROC_READ_ONLY",
        ["portfolio.processes.read"],
        unit=w.unit,
    )
    m.ITProcess.objects.filter(pk=w.process.pk).update(owner=read_only_owner)
    client.force_login(read_only_owner)
    assert client.post(url, {"enable": "0"}).status_code == 403
    assert engine.live_deployment(w.process).project_use is True

    # Restore authorized owner
    m.ITProcess.objects.filter(pk=w.process.pk).update(owner=w.owner)

    # 3. Disabled "processes" module -> blocked (403/404) and does not mutate project_use
    mod_cfg, _ = ModuleConfiguration.objects.get_or_create(pk=1)
    original_disabled = list(mod_cfg.disabled_keys or [])
    try:
        mod_cfg.disabled_keys = [*original_disabled, "processes"]
        mod_cfg.save(update_fields=["disabled_keys"])
        client.force_login(w.owner)
        assert client.post(url, {"enable": "0"}).status_code in {403, 404}
        assert engine.live_deployment(w.process).project_use is True
    finally:
        mod_cfg.disabled_keys = original_disabled
        mod_cfg.save(update_fields=["disabled_keys"])

    # 4. Authorized owner with PROCESSES_MANAGE:update toggles project_use cleanly.
    client.force_login(w.owner)
    res_ok = client.post(
        url,
        {"enable": "0"},
        HTTP_REFERER=reverse("management:process-detail", args=[w.process.pk]),
    )
    assert res_ok.status_code == 302
    assert engine.live_deployment(w.process).project_use is False


# ---------------------------------------------------------------------------
# G-17: Inactive InstitutionalPage Blocked Across Prepare, Publish & Public Portal
# ---------------------------------------------------------------------------


def test_g17_inactive_institutional_page_blocked_and_hidden_publicly(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = m.InstitutionalPage.objects.create(
        slug="inicio",
        title="Digital Governance Charter",
        summary="Summary of charter",
        body="Full charter content",
        active=True,
    )

    pub = prepare_draft(page, editor)
    submit_for_review(pub, editor, publisher)
    snapshot = approve(pub, publisher)

    assert client.get(reverse("public:page-detail", args=[snapshot.slug])).status_code == 200
    assert "Digital Governance Charter" in client.get(reverse("public:pages")).content.decode()
    assert client.get(reverse("public:home")).context["institutional"] is not None

    # Deactivate page -> immediately hidden on public portal and source picker, and blocked in workflow.
    page.active = False
    page.save(update_fields=["active", "updated_at"])

    assert client.get(reverse("public:page-detail", args=[snapshot.slug])).status_code == 404
    assert "Digital Governance Charter" not in client.get(reverse("public:pages")).content.decode()
    assert client.get(reverse("public:home")).context["institutional"] is None

    client.force_login(editor)
    source_res = client.get(reverse("management:publication-source-list"), {"type": m.PublicationResource.PAGE})
    assert source_res.status_code == 200
    assert "Digital Governance Charter" not in source_res.content.decode()

    with pytest.raises(ValidationError):
        resource_payload(page)
    with pytest.raises(ValidationError):
        prepare_draft(page, editor)


# ---------------------------------------------------------------------------
# G-18b: Scoped Visibility Enforced Before Locks / Action Capability Oracles (404 vs 403)
# ---------------------------------------------------------------------------


def test_g18b_cross_unit_endpoints_return_404_instead_of_403_or_locking_foreign_rows(
    client, user_factory, unit, other_unit
):
    unit_a_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_a_mgr, role_id=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_a_mgr, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    unit_b_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)

    foreign_service = m.Service.objects.create(
        name="Foreign Service",
        description="Confidential Unit B service",
        service_type="TECHNICAL",
        unit=other_unit,
    )
    risk_cat, _ = m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.RISK_CATEGORY,
        code="OPERATIONAL",
        defaults={"label": "Operational", "sort_order": 1},
    )
    foreign_risk = m.GovernanceRisk.objects.create(
        code="RSK-B-01",
        title="Foreign Risk",
        description="Unit B internal risk",
        category=risk_cat,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=2,
        next_review=timezone.localdate() + timedelta(days=90),
        unit=other_unit,
        owner=unit_b_mgr,
    )
    indicator_unit, _ = m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.INDICATOR_UNIT,
        code="PCT",
        defaults={"label": "Percent", "sort_order": 1},
    )
    foreign_indicator = m.PerformanceIndicator.objects.create(
        code="IND-B-01",
        name="Foreign Indicator",
        description="Measures foreign service availability",
        service=foreign_service,
        unit_of_measure=indicator_unit,
        management_level=m.IndicatorManagementLevel.OPERATIONAL,
        nature=m.IndicatorNature.OUTPUT,
        periodicity=m.IndicatorPeriodicity.ON_DEMAND,
        direction=m.IndicatorDirection.AT_LEAST,
        target_value=Decimal("95.00"),
        calculation_method="Uptime / Total",
        unit=other_unit,
        owner=unit_b_mgr,
    )
    foreign_measurement = m.IndicatorMeasurement.objects.create(
        indicator=foreign_indicator,
        period_start=timezone.localdate() - timedelta(days=7),
        period_end=timezone.localdate() - timedelta(days=1),
        actual_value=Decimal("90.00"),
        measured_by=unit_b_mgr,
    )
    continuity_strategy, _ = m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.CONTINUITY_STRATEGY,
        code="WARM_STANDBY",
        defaults={"label": "Warm standby", "sort_order": 1},
    )
    foreign_continuity = m.ContinuityPlan.objects.create(
        code="BCP-B-01",
        title="Foreign Continuity Plan",
        service=foreign_service,
        unit=other_unit,
        owner=unit_b_mgr,
        strategy=continuity_strategy,
        activation_criteria="Outage > 4h",
        recovery_procedure="Restore backup",
        communication_plan="Notify stakeholders",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    foreign_supplier = m.Supplier.objects.create(
        legal_name="Unit B Exclusive Supplier",
        tax_id="33444555000143",
        tax_country="BR",
    )
    foreign_contract = m.Contract.objects.create(
        number="999",
        year=2026,
        object="Foreign Contract",
        supplier=foreign_supplier,
        unit=other_unit,
    )
    foreign_eval = m.SupplierEvaluation.objects.create(
        supplier=foreign_supplier,
        contract=foreign_contract,
        unit=other_unit,
        evaluator=unit_b_mgr,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate() - timedelta(days=1),
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Adequate performance",
    )

    # HTML management views: cross-unit access returns 404 (not 403 oracle)
    client.force_login(unit_a_mgr)
    assert client.get(reverse("management:service-edit", args=[foreign_service.pk])).status_code == 404
    assert client.get(reverse("management:risk-edit", args=[foreign_risk.pk])).status_code == 404
    assert (
        client.post(
            reverse("management:measurement-submit", args=[foreign_measurement.pk]),
            {"reviewer": str(unit_b_mgr.pk)},
        ).status_code
        == 404
    )
    assert client.get(reverse("management:continuity-edit", args=[foreign_continuity.pk])).status_code == 404
    assert (
        client.get(reverse("management:supplier-evaluation-edit", args=[foreign_eval.pk])).status_code == 404
    )

    # GRC API: RiskProgramViewSet.include checks visible_risks BEFORE central_manager -> 404 (not 403)
    program, _ = m.RiskManagementProgram.objects.get_or_create(code="RISCOS-TI")
    api = APIClient()
    api.force_authenticate(unit_a_mgr)
    res_include = api.post(
        reverse("risk-program-include", args=[program.pk]),
        {"risk": str(foreign_risk.pk)},
        format="json",
    )
    assert res_include.status_code == 404

    # GRC API: ReferralSerializer scopes risk queryset so foreign risk UUID cannot be locked or leaked
    res_referral = api.post(
        reverse("risk-referral-list"),
        {
            "risk": str(foreign_risk.pk),
            "authority": "Audit Court",
            "reference": "PROC-1",
            "sent_on": str(timezone.localdate()),
            "expected_on": str(timezone.localdate() + timedelta(days=30)),
        },
        format="json",
    )
    assert res_referral.status_code == 400
    assert "risk" in _error_detail(res_referral)


def test_publication_resources_all_scope_includes_institutional_plans_suppliers_and_pages(
    user_factory, unit
):
    from core.unit_scope import UnitScope
    from governance.services.publication import _publication_resources
    from tests.support.planning import _cycle

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    supplier = m.Supplier.objects.create(
        legal_name="All Scope Supplier",
        tax_id="44555666000130",
        tax_country="BR",
    )
    page = m.InstitutionalPage.objects.create(
        title="Institutional Transparency",
        slug="institutional-transparency-all-scope",
        summary="Summary",
        body="Body",
    )
    cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=reviewer,
        approver=reviewer,
        suffix="ALLPUB",
    )
    inst_plan = cycle.plans.filter(unit__isnull=True).get()
    pub_plan = m.Publication.objects.create(
        resource_type=m.PublicationResource.PLAN,
        resource_id=str(inst_plan.pk),
        slug="pub-inst-plan-all",
        title="Institutional Plan Pub",
        created_by=reviewer,
        updated_by=reviewer,
    )
    pub_supplier = m.Publication.objects.create(
        resource_type=m.PublicationResource.SUPPLIER,
        resource_id=str(supplier.pk),
        slug="pub-supplier-all",
        title="Supplier Pub",
        created_by=reviewer,
        updated_by=reviewer,
    )
    pub_page = m.Publication.objects.create(
        resource_type=m.PublicationResource.PAGE,
        resource_id=str(page.pk),
        slug="pub-page-all",
        title="Page Pub",
        created_by=reviewer,
        updated_by=reviewer,
    )
    scope_all_unit = UnitScope(
        unit_ids=frozenset({str(unit.pk)}),
        content="all",
        unit_id=str(unit.pk),
    )
    matched_unit_auth = set(
        m.Publication.objects.filter(_publication_resources({str(unit.pk)}, scope_all_unit)).values_list(
            "pk", flat=True
        )
    )
    assert pub_plan.pk in matched_unit_auth
    matched_global_auth = set(
        m.Publication.objects.filter(_publication_resources(None, scope_all_unit)).values_list(
            "pk", flat=True
        )
    )
    assert {pub_plan.pk, pub_supplier.pk, pub_page.pk} <= matched_global_auth
