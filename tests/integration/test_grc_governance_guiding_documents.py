from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.forms import BaselineRequirementForm
from compliance.models import BaselineRevision, ComplianceProgram, SCFCatalogRelease
from compliance.services.programs import add_normative_requirement
from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    PlanningVisibility,
    PublicationResource,
    PublicationState,
)
from governance.services import publication as publication_service
from governance.services.guiding_documents import (
    approve_revision,
    revoke_revision,
    save_revision_source,
    submit_revision,
    update_revision,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from tests.support.client import without_analysis_html
from tests.support.frontend import has_control
from tests.support.grc_governance import _catalog as _catalog
from tests.support.grc_governance import _draft_revision as _draft_revision


@pytest.mark.django_db
def test_normative_flow_snapshot_and_selective_publication(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    release, control = _catalog(author, "2")
    document = GuidingDocument.objects.create(
        code="POL-GRC",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    first = _draft_revision(document, release, control, author, title="Original GRC policy")
    submit_revision(first, author, approver)
    with pytest.raises(ValidationError, match="designated reviewer"):
        approve_revision(first, author)
    approve_revision(first, approver)
    first.refresh_from_db()
    assert first.state == GuidingDocumentRevisionState.APPROVED
    first.title = "Improper change"
    with pytest.raises(ValidationError, match="immutable"):
        first.save()

    program = ComplianceProgram.objects.create(code="GRC", name="GRC", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    snapshot = add_normative_requirement(
        baseline,
        first,
        classification="MCR",
        rationale="Institutional obligation",
    )
    assert snapshot.title == "Original GRC policy"
    assert list(snapshot.controls.values_list("code", flat=True)) == ["GOV-01"]

    client.force_login(author)
    assert client.get(reverse("management:guiding-document-list")).status_code == 200
    assert client.get(reverse("management:guiding-document-detail", args=[document.pk])).status_code == 200
    assert client.get(reverse("management:governance-overview")).status_code == 200
    api_document = client.get(f"/api/v1/governance/guiding-documents/{document.pk}/")
    assert api_document.status_code == 200
    assert api_document.json()["current_status"] == GuidingDocumentRevisionState.APPROVED
    api_requirements = client.get("/api/v1/management/compliance/baseline-requirements/")
    assert api_requirements.status_code == 200
    assert api_requirements.json()["results"][0]["content_hash"] == first.content_hash

    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    public_url = reverse("public:guiding-document-detail", args=[document.slug])
    assert "Original GRC policy" in without_analysis_html(client.get(public_url).content.decode())

    second = _draft_revision(
        document,
        release,
        control,
        author,
        number=2,
        title="Revised GRC policy",
    )
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    first.refresh_from_db()
    assert first.state == GuidingDocumentRevisionState.SUPERSEDED
    still_public = client.get(public_url)
    assert "Original GRC policy" in without_analysis_html(still_public.content.decode())
    assert "Revised GRC policy" not in without_analysis_html(still_public.content.decode())

    revoke_revision(second, author, reason="Regulation superseded by new guidance.")
    assert client.get(public_url).status_code == 404
    snapshot.refresh_from_db()
    assert snapshot.title == "Original GRC policy"
    publication.refresh_from_db()
    assert publication.state == PublicationState.WITHDRAWN


@pytest.mark.django_db
def test_institutional_plan_flow_freezes_oeis_redacts_and_excludes_compliance(
    client,
    user_factory,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    review_role = AccessRole.objects.create(
        code="GUIDING_DOC_REVIEW_ONLY_TEST",
        name="Guiding document reviewer only",
    )
    review_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "governance.guiding_documents.read",
                "governance.guiding_documents.review",
                "governance.guiding_documents.approve",
                "governance.strategy.read",
                "governance.strategy.create",
            }
        )
    )
    reviewer = user_factory(role=None, username="pei.review.only")
    RoleAssignment.objects.create(user=reviewer, role=review_role, unit=None)
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    approval_body = GovernanceBody.objects.create(
        code="CONSUP-PEI-TEST",
        name="Higher Council for the PEI",
        mandate="Approve the institutional plan.",
        chair=reviewer,
    )
    today = timezone.localdate()
    document = GuidingDocument.objects.create(
        code="PEI-FLUXO",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Institutional Strategic Plan",
        summary="Directs the institutional results.",
        issuer="Senior management",
        reference="PEI-FLUXO-R1",
        jurisdiction="Institutional",
        approval_body=approval_body,
        published_on=today,
        effective_from=today,
        effective_to=today + timedelta(days=1460),
        next_review=today + timedelta(days=365),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-flow",
        created_by=author,
    )
    save_revision_source(revision, url=revision.url)

    with pytest.raises(ValidationError, match="at least one organizational goal"):
        submit_revision(revision, author, reviewer)

    public_identity = InstitutionalObjective.objects.create(
        document=document,
        code="OEI-01",
    )
    public_objective = InstitutionalObjectiveVersion.objects.create(
        objective=public_identity,
        document_revision=revision,
        title="Raise the quality of institutional services",
        description="Steer the organization towards verifiable results.",
        expected_outcome="Priority services with demonstrated quality.",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    restricted_identity = InstitutionalObjective.objects.create(
        document=document,
        code="OEI-02",
    )
    restricted_objective = InstitutionalObjectiveVersion.objects.create(
        objective=restricted_identity,
        document_revision=revision,
        title="OEI-RESTRICTED-DO-NOT-PUBLISH",
        description="RESTRICTED-INSTITUTIONAL-CONTENT",
        expected_outcome="Restricted institutional result.",
        sort_order=20,
        visibility=PlanningVisibility.RESTRICTED,
    )

    submit_revision(revision, author, reviewer)
    revision.refresh_from_db()
    assert len(revision.content_hash) == 64
    public_objective.title = "Change attempt after submission"
    with pytest.raises(ValidationError, match="editable review"):
        public_objective.save()
    with pytest.raises(ValidationError, match="designated reviewer"):
        approve_revision(revision, author)

    approve_revision(revision, reviewer)
    revision.refresh_from_db()
    document.refresh_from_db()
    assert revision.state == GuidingDocumentRevisionState.APPROVED
    assert document.current_revision == revision
    assert not reviewer.role_assignments.filter(
        role__capabilities__code=CapabilityCode.GUIDING_DOCUMENTS_MANAGE
    ).exists()

    publication = prepare_draft(document, editor)
    assert publication.resource_type == PublicationResource.GUIDING_DOCUMENT
    assert publication.draft_payload["institutional_objectives"] == [
        {
            "code": "OEI-01",
            "title": "Raise the quality of institutional services",
            "description": "Steer the organization towards verifiable results.",
            "expected_outcome": ("Priority services with demonstrated quality."),
            "theme": "",
            "indicator_targets": [],
            "sort_order": 10,
        },
        {
            "redacted": True,
            "marker": "Non-public content omitted.",
            "sort_order": 20,
        },
    ]
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    public_response = client.get(reverse("public:guiding-document-detail", args=[document.slug]))
    assert public_response.status_code == 200
    public_body = without_analysis_html(public_response.content.decode())
    assert "Organizational objectives" in public_body
    assert "Raise the quality of institutional services" in public_body
    assert "Non-public content omitted." in public_body
    assert restricted_objective.title not in public_body
    assert restricted_objective.description not in public_body

    release, _control = _catalog(author, "30")
    program = ComplianceProgram.objects.create(
        code="PEI-EXCLUSION",
        name="PEI exclusion from compliance",
    )
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    form = BaselineRequirementForm(baseline=baseline)
    assert revision not in form.fields["source_revision"].queryset
    with pytest.raises(ValidationError, match="not compliance requirements"):
        add_normative_requirement(baseline, revision, classification="MCR")

    client.force_login(author)
    identities = client.get("/api/v1/governance/guiding-documents/institutional-objectives/")
    versions = client.get("/api/v1/governance/guiding-documents/institutional-objective-versions/")
    assert identities.status_code == 200
    assert versions.status_code == 200
    assert {item["id"] for item in identities.json()["results"]} == {
        str(public_identity.pk),
        str(restricted_identity.pk),
    }
    assert {item["id"] for item in versions.json()["results"]} == {
        str(public_objective.pk),
        str(restricted_objective.pk),
    }


@pytest.mark.django_db
def test_new_guiding_document_and_oetic_routes_replace_legacy_routes(
    client,
    user_factory,
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    assert client.get(reverse("management:guiding-document-list")).status_code == 200
    assert client.get(reverse("management:objective-list")).status_code == 200
    assert client.get(reverse("public:guiding-documents")).status_code == 200
    assert client.get("/api/v1/governance/guiding-documents/").status_code == 200
    assert client.get("/api/v1/management/strategy/ict-objectives/").status_code == 200

    for legacy_url in (
        "/manage/governance/normativos/",
        "/normativos/",
        "/api/v1/governance/normativos/",
        "/api/v1/governance/normativos-revisoes/",
        "/manage/management/planning/objectives/",
    ):
        assert client.get(legacy_url).status_code == 404, legacy_url


@pytest.mark.django_db
def test_publication_approval_rejects_a_revision_revoked_during_preparation(
    unit,
    user_factory,
    monkeypatch,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    release, control = _catalog(author, "20")
    document = GuidingDocument.objects.create(
        code="POL-REVOKE-RACE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    original_resource_payload = publication_service.resource_payload

    def revoke_after_payload(resource):
        payload = original_resource_payload(resource)
        revoke_revision(revision, author, reason="Concurrent test revocation.")
        return payload

    monkeypatch.setattr(publication_service, "resource_payload", revoke_after_payload)
    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)

    with pytest.raises(ValidationError, match="revoked"):
        approve(publication, publisher)

    assert not publication.snapshots.exists()


@pytest.mark.django_db
def test_who_edited_a_draft_cannot_review_it(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "21")
    document = GuidingDocument.objects.create(code="POL-EDITORS", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    revision.summary = "Rewritten by a second manager."
    update_revision(revision, editor, source_kind=revision.source_kind, url=revision.url)

    with pytest.raises(ValidationError):
        submit_revision(revision, author, editor)
    assert submit_revision(revision, author, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)).reviewer


@pytest.mark.django_db
def test_publication_approval_rejects_a_revision_superseded_during_preparation(
    unit,
    user_factory,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    release, control = _catalog(author, "21")
    document = GuidingDocument.objects.create(
        code="POL-SUPERSEDED-DRAFT",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    first = _draft_revision(document, release, control, author)
    submit_revision(first, author, approver)
    approve_revision(first, approver)
    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)

    second = _draft_revision(document, release, control, author, number=2)
    submit_revision(second, author, approver)
    approve_revision(second, approver)

    with pytest.raises(ValidationError, match="no longer publicable"):
        approve(publication, publisher)

    assert not publication.snapshots.exists()


@pytest.mark.django_db
def test_guiding_document_list_filters_by_any_revision_state(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "10")
    document = GuidingDocument.objects.create(
        code="PAD-DRAFT-FILTER",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    _draft_revision(document, release, control, author)
    client.force_login(author)

    response = client.get(reverse("management:guiding-document-list"), {"status": "DRAFT"})

    assert response.status_code == 200
    assert document.code in without_analysis_html(response.content.decode())


@pytest.mark.django_db
def test_guiding_documents_awaiting_my_review_are_one_focus_away(client, unit, user_factory):
    author, reviewer, other_reviewer = (
        user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(3)
    )
    release, control = _catalog(author, "11")
    waiting, other = (
        GuidingDocument.objects.create(code=code, kind="POLICY", unit=unit, owner=author)
        for code in ("POL-WAITING", "POL-OTHER")
    )
    submit_revision(_draft_revision(waiting, release, control, author), author, reviewer)
    submit_revision(_draft_revision(other, release, control, author), author, other_reviewer)
    focus = reverse("management:guiding-document-list") + "?focus=review"

    client.force_login(reviewer)
    assert {item.pk for item in client.get(focus).context["page"]} == {waiting.pk}
    assert f'href="{focus}' in client.get(reverse("management:task-list")).text
    # The governance overview, where guiding documents sit, lists them.
    priorities = client.get(reverse("management:governance-overview")).context["priorities"]
    assert priorities[0]["url"].startswith(focus) and priorities[0]["state"] == "1 waiting"
    client.force_login(author)
    assert not client.get(focus).context["page"]


@pytest.mark.django_db
def test_scf_catalog_is_listed_as_a_framework_normative(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    _catalog(manager, "26")
    release = SCFCatalogRelease.objects.get(is_builtin=True)
    client.force_login(manager)

    response = client.get(
        reverse("management:guiding-document-list"),
        {**{"kind": "FRAMEWORK"}, "scope_content": "institutional", "scope_unit": "all"},
    )

    assert response.status_code == 200
    content = without_analysis_html(response.content.decode())
    row = next(row for row in re.findall(r"<tr\b[^>]*>.*?</tr>", content, re.DOTALL) if "SCF catalog" in row)
    assert has_control(row, "SCF", tag="a", href=reverse("compliance:catalog-list"))
    assert "Framework" in row
    assert has_control(
        row, str(release), tag="a", href=reverse("compliance:catalog-detail", args=[release.pk])
    )
    assert "No guiding document found." not in content

    catalog_link = f'href="{reverse("compliance:catalog-list")}"'
    assert catalog_link in without_analysis_html(
        client.get(
            reverse("management:guiding-document-list"),
            {**{"q": "SCF catalog"}, "scope_content": "institutional", "scope_unit": "all"},
        ).content.decode()
    )
    assert catalog_link in without_analysis_html(
        client.get(
            reverse("management:guiding-document-list"),
            {**{"q": release.version}, "scope_content": "institutional", "scope_unit": "all"},
        ).content.decode()
    )
    assert catalog_link not in without_analysis_html(
        client.get(
            reverse("management:guiding-document-list"),
            {**{"kind": "POLICY"}, "scope_content": "institutional", "scope_unit": "all"},
        ).content.decode()
    )
    assert catalog_link not in without_analysis_html(
        client.get(
            reverse("management:guiding-document-list"),
            {**{"status": "DRAFT"}, "scope_content": "institutional", "scope_unit": "all"},
        ).content.decode()
    )
    assert catalog_link not in without_analysis_html(
        client.get(
            reverse("management:guiding-document-list"),
            {**{"q": "LGPD"}, "scope_content": "institutional", "scope_unit": "all"},
        ).content.decode()
    )


def _revision_create_url(document):
    return reverse("management:guiding-document-revision-create", args=[document.pk])


@pytest.mark.django_db
def test_new_revision_starts_from_the_current_revision(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "31")
    document = GuidingDocument.objects.create(
        code="POL-PREFILL",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    first = _draft_revision(document, release, control, author, title="Approved policy")
    submit_revision(first, author, approver)
    approve_revision(first, approver)
    client.force_login(author)

    form = client.get(_revision_create_url(document)).context["form"]

    assert form["title"].value() == "Approved policy"
    assert form["issuer"].value() == first.issuer
    assert form["catalog_release"].value() == release.pk
    assert [item["id"] for item in form.control_picker["selected_items"]] == [str(control.pk)]
    assert not form["file"].value()


@pytest.mark.django_db
def test_revision_form_requires_catalog_and_controls_by_type_and_reports_every_gap_at_once(
    client, unit, user_factory
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    policy, plan = (
        GuidingDocument.objects.create(
            code=code, kind=kind, unit=scope, owner=author, visibility=GuidingDocumentVisibility.INTERNAL
        )
        for code, kind, scope in (
            ("POL-REQ", "POLICY", unit),
            ("PLAN-REQ", GuidingDocumentKind.INSTITUTIONAL_PLAN, None),
        )
    )
    client.force_login(author)

    form = client.get(_revision_create_url(policy)).context["form"]
    assert form.fields["catalog_release"].required and form.fields["controls"].required
    assert str(form.fields["file"].label) == "PDF file"
    assert "catalog_release" not in client.get(_revision_create_url(plan)).context["form"].fields

    response = client.post(
        _revision_create_url(policy),
        {
            "title": "Policy",
            "summary": "Summary",
            "issuer": "Issuer",
            "reference": "POL-REQ-1",
            "source_kind": GuidingDocumentSourceKind.FILE,
        },
    )
    assert {"catalog_release", "controls", "file"} <= set(response.context["form"].errors)


@pytest.mark.django_db
def test_revision_form_asks_to_attach_the_file_again_after_errors(client, unit, user_factory):
    from django.core.files.uploadedfile import SimpleUploadedFile

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(
        code="POL-FILE", kind="POLICY", unit=unit, owner=author, visibility=GuidingDocumentVisibility.INTERNAL
    )
    client.force_login(author)
    url = _revision_create_url(document)
    assert "Attach the file again" not in client.get(url).content.decode()

    response = client.post(
        url,
        {
            "source_kind": GuidingDocumentSourceKind.FILE,
            "file": SimpleUploadedFile("policy.pdf", b"%PDF-1.7", content_type="application/pdf"),
        },
    )

    assert response.status_code == 200
    assert "Attach the file again" in response.content.decode()


@pytest.mark.django_db
def test_first_publishable_approval_tells_the_editorial_team_once(unit, user_factory):
    from core.models import Notification

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    release, control = _catalog(author, "40")
    document = GuidingDocument.objects.create(
        code="POL-EDITORIAL",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    internal = GuidingDocument.objects.create(code="POL-INTERNAL", kind="POLICY", unit=unit, owner=author)
    for item in (document, internal):
        revision = _draft_revision(item, release, control, author)
        submit_revision(revision, author, approver)
        approve_revision(revision, approver)

    notices = Notification.objects.filter(dedup_key__startswith="guiding-document-publishable:")
    assert [(notice.recipient, notice.title) for notice in notices] == [
        (editor, "Guiding document ready to publish: POL-EDITORIAL")
    ]
    # Once a publication exists, a new revision only tells it is outdated.
    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    second = _draft_revision(document, release, control, author, number=2)
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    assert notices.count() == 1


@pytest.mark.django_db
def test_document_made_publishable_after_approval_tells_the_other_editors(client, unit, user_factory):
    from core.models import Notification

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=author, role_id=Role.EDITOR, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    release, control = _catalog(author, "41")
    document = GuidingDocument.objects.create(code="POL-LATER", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    notices = Notification.objects.filter(dedup_key__startswith="guiding-document-publishable:")
    assert not notices.exists()

    client.force_login(author)
    response = client.post(
        reverse("management:guiding-document-edit", args=[document.pk]),
        {
            "code": document.code,
            "kind": "POLICY",
            "unit": unit.pk,
            "owner": author.pk,
            "visibility": GuidingDocumentVisibility.PUBLISHABLE,
        },
    )
    assert response.status_code == 302
    # Whoever made it publishable is not told about their own change.
    assert [notice.recipient for notice in notices] == [editor]


@pytest.mark.django_db
def test_budget_manager_opens_listed_guiding_documents_within_scope(client, unit, other_unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    global_budget = user_factory(role=Role.BUDGET_MANAGER)
    scoped_budget = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    institutional = GuidingDocument.objects.create(code="POL-INST", kind="POLICY", unit=None, owner=author)
    local_doc = GuidingDocument.objects.create(code="POL-UNIT", kind="POLICY", unit=unit, owner=author)
    foreign_doc = GuidingDocument.objects.create(
        code="POL-FOREIGN", kind="POLICY", unit=other_unit, owner=author
    )

    client.force_login(global_budget)
    list_response = client.get(reverse("management:guiding-document-list"))
    assert list_response.status_code == 200
    listed_ids = {
        item.pk for item in list_response.context["page"] if not getattr(item, "is_scf_catalog", False)
    }
    assert {institutional.pk, local_doc.pk, foreign_doc.pk} <= listed_ids
    for doc in (institutional, local_doc, foreign_doc):
        detail = client.get(reverse("management:guiding-document-detail", args=[doc.pk]))
        assert detail.status_code == 200
        assert doc.code in detail.content.decode()

    client.force_login(scoped_budget)
    scoped_list = client.get(reverse("management:guiding-document-list"))
    scoped_ids = {
        item.pk for item in scoped_list.context["page"] if not getattr(item, "is_scf_catalog", False)
    }
    assert {institutional.pk, local_doc.pk} <= scoped_ids
    assert foreign_doc.pk not in scoped_ids
    assert (
        client.get(reverse("management:guiding-document-detail", args=[institutional.pk])).status_code == 200
    )
    assert client.get(reverse("management:guiding-document-detail", args=[local_doc.pk])).status_code == 200
    assert client.get(reverse("management:guiding-document-detail", args=[foreign_doc.pk])).status_code == 404
    assert (
        client.get(
            reverse("management:guiding-document-detail", args=[local_doc.pk]) + "?tab=versions"
        ).status_code
        == 403
    )
