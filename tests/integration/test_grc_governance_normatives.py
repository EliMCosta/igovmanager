from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.urls import reverse

from compliance.models import BaselineRevision, ComplianceProgram, SCFControl
from compliance.services.programs import activate_baseline, add_normative_requirement, baseline_diff
from core.models import BackgroundJob, Notification, Role
from governance.forms import GuidingDocumentForm, GuidingDocumentRevisionForm
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
)
from governance.services.guiding_documents import (
    approve_revision,
    inspect_guiding_document_pdf,
    return_revision,
    revoke_revision,
    schedule_guiding_document_alerts,
    submit_revision,
)
from governance.services.publication import prepare_draft
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.client import without_analysis, without_analysis_html
from tests.support.grc_governance import _active_pdf_bytes as _active_pdf_bytes
from tests.support.grc_governance import _catalog as _catalog
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.grc_governance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.planning_helpers import plan_execution as plan_execution


@pytest.mark.django_db
def test_normative_revocation_locks_instrument_before_revision(
    unit,
    user_factory,
    monkeypatch,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "22")
    document = GuidingDocument.objects.create(
        code="POL-REVOKE-LOCKS",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)

    lock_order = []
    instrument_select_for_update = GuidingDocument.objects.select_for_update
    revision_select_for_update = GuidingDocumentRevision.objects.select_for_update

    def lock_instrument(*args, **kwargs):
        lock_order.append("document")
        return instrument_select_for_update(*args, **kwargs)

    def lock_revision(*args, **kwargs):
        lock_order.append("revision")
        return revision_select_for_update(*args, **kwargs)

    monkeypatch.setattr(GuidingDocument.objects, "select_for_update", lock_instrument)
    monkeypatch.setattr(GuidingDocumentRevision.objects, "select_for_update", lock_revision)

    revoke_revision(revision, author, reason="Revocation to validate the blocking order.")

    # Audit snapshots may reacquire rows already locked by this transaction.
    assert list(dict.fromkeys(lock_order)) == ["document", "revision"]


@pytest.mark.django_db
def test_submitted_normative_revision_rejects_stale_mutation_and_delete(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "3")
    document = GuidingDocument.objects.create(
        code="POL-IMMUTABLE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    stale = GuidingDocumentRevision.objects.get(pk=revision.pk)

    submit_revision(revision, author, reviewer)

    stale.title = "Concurrent change"
    with pytest.raises(ValidationError, match="Submission reviews are immutable"):
        stale.save()
    with pytest.raises(ValidationError, match="editable"):
        stale.delete()
    with pytest.raises(ValidationError, match="SCF mapping"):
        stale.controls.clear()


@pytest.mark.django_db
def test_returned_normative_revision_remains_in_submitter_tasks(unit, user_factory):
    creator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    submitter = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(creator, "r")
    document = GuidingDocument.objects.create(
        code="POL-RETURN-TASK",
        kind="POLICY",
        unit=unit,
        owner=creator,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, creator)
    submit_revision(revision, submitter, reviewer)
    return_revision(revision, reviewer, reason="Complement the regulatory rationale.")
    revision.refresh_from_db()
    revision.controls.clear()
    revision.controls.add(control)

    tasks = collect_open_responsibilities(submitter, raw_domain="documentos-direcionadores")["tasks"]

    assert [(item["url"], item["state"]) for item in tasks] == [
        (reverse("management:guiding-document-detail", args=[document.pk]), "Fix and resend")
    ]


@pytest.mark.django_db
def test_normative_approval_rejects_content_hash_mismatch(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "4")
    document = GuidingDocument.objects.create(
        code="POL-HASH",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(title="Tampered content")

    with pytest.raises(ValidationError, match="registered hash"):
        approve_revision(revision, approver)


@pytest.mark.django_db
def test_normative_owner_without_permission_cannot_receive_or_read_document(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    release, control = _catalog(manager, "5")
    with pytest.raises(ValidationError, match="responsible shall act"):
        GuidingDocument.objects.create(
            code="POL-OWNER-INVALID",
            kind="POLICY",
            unit=unit,
            owner=owner,
            visibility=GuidingDocumentVisibility.INTERNAL,
        )
    document = GuidingDocument.objects.create(
        code="POL-OWNER",
        kind="POLICY",
        unit=unit,
        owner=manager,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, manager)
    GuidingDocument.objects.filter(pk=document.pk).update(owner=owner)
    client.force_login(owner)

    # Without governance read the list answers 403 instead of an empty page.
    assert client.get(reverse("management:guiding-document-list")).status_code == 403
    assert client.get(reverse("management:guiding-document-detail", args=[document.pk])).status_code in {
        403,
        404,
    }
    assert client.get(f"/api/v1/governance/guiding-documents/{document.pk}/").status_code in {
        403,
        404,
    }
    assert client.get(f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/").status_code in {
        403,
        404,
    }


@pytest.mark.django_db
def test_baseline_activation_rejects_revoked_normative_requirement(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "13")
    document = GuidingDocument.objects.create(
        code="POL-REVOGADA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    program = ComplianceProgram.objects.create(code="REV", name="Revoked", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    add_normative_requirement(baseline, revision, classification="MCR")
    item = baseline.controls.get()
    item.owner = author
    item.target_maturity = 3
    item.save()
    revoke_revision(revision, author, reason="Regulatory source revoked.")

    with pytest.raises(ValidationError, match="remain approved"):
        plan_execution(baseline=baseline)
        activate_baseline(baseline, author)

    baseline.refresh_from_db()
    assert baseline.state == "DRAFT"


@pytest.mark.django_db(transaction=True)
def test_baseline_activation_locks_normative_requirements(unit, user_factory, monkeypatch):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "21")
    document = GuidingDocument.objects.create(
        code="POL-BASELINE-LOCK",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    program = ComplianceProgram.objects.create(code="LOCK", name="Lock", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    add_normative_requirement(baseline, revision, classification="MCR")
    item = baseline.controls.get()
    item.owner = author
    item.target_maturity = 3
    item.save()
    lock_states = []
    select_for_update = GuidingDocumentRevision.objects.select_for_update

    def tracked_select_for_update(*args, **kwargs):
        lock_states.append(connection.in_atomic_block)
        return select_for_update(*args, **kwargs)

    monkeypatch.setattr(GuidingDocumentRevision.objects, "select_for_update", tracked_select_for_update)

    plan_execution(baseline=baseline)
    activate_baseline(baseline, author)

    assert lock_states == [True]


@pytest.mark.django_db
def test_required_normative_owner_returns_form_error():
    form = GuidingDocumentForm(
        {
            "code": "POL-NO-OWNER",
            "kind": "POLICY",
            "unit": "",
            "owner": "",
            "visibility": GuidingDocumentVisibility.INTERNAL,
        }
    )

    assert not form.is_valid()
    assert "owner" in form.errors


@pytest.mark.django_db
def test_normative_revision_form_switches_file_to_link(user_factory, tmp_path):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "15")
    document = GuidingDocument.objects.create(
        code="PAD-TROCA-FONTE",
        kind="STANDARD",
        owner=manager,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        revision = GuidingDocumentRevision.objects.create(
            document=document,
            revision=1,
            title="Standard with PDF",
            summary="Summary",
            issuer="iGovManager",
            reference="PAD-TROCA-FONTE-1",
            catalog_release=release,
            source_kind=GuidingDocumentSourceKind.FILE,
            file=SimpleUploadedFile("existing.pdf", _passive_pdf_bytes()),
            original_name="existing.pdf",
            mime_type="application/pdf",
            size=100,
            source_sha256="a" * 64,
            created_by=manager,
        )
        revision.controls.add(control)
        form = GuidingDocumentRevisionForm(
            {
                "title": revision.title,
                "summary": revision.summary,
                "issuer": revision.issuer,
                "reference": revision.reference,
                "catalog_release": str(release.pk),
                "controls": [str(control.pk)],
                "source_kind": GuidingDocumentSourceKind.LINK,
                "url": "https://example.gov/standard",
            },
            instance=revision,
        )

        assert form.is_valid(), form.errors
        saved = form.save(commit=False)
        assert not saved.file
        assert without_analysis(saved.url) == "https://example.gov/standard"


@pytest.mark.django_db
def test_normative_revision_form_uses_initial_catalog_for_control_options(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "18")

    form = GuidingDocumentRevisionForm(
        initial={
            "catalog_release": release,
            "controls": SCFControl.objects.filter(pk=control.pk),
        }
    )

    assert list(form.fields["controls"].queryset) == [control]


@pytest.mark.django_db
def test_baseline_diff_detects_a_new_revision_with_the_same_reference(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "9")
    document = GuidingDocument.objects.create(
        code="POL-DIFF",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    first = _draft_revision(document, release, control, author, title="Original policy")
    submit_revision(first, author, approver)
    approve_revision(first, approver)

    program = ComplianceProgram.objects.create(code="DIFF", name="Diff", unit=unit)
    current = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    add_normative_requirement(current, first, classification="MCR")
    BaselineRevision.objects.filter(pk=current.pk).update(state="ACTIVE")
    program.current_baseline = current
    program.save(update_fields=["current_baseline", "updated_at"])

    second = _draft_revision(
        document,
        release,
        control,
        author,
        number=2,
        title="Revised policy",
    )
    second.reference = first.reference
    second.save()
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    candidate = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=2,
        created_by=author,
    )
    add_normative_requirement(candidate, second, classification="MCR")

    diff = baseline_diff(candidate)

    assert diff["sources_included"] == []
    assert diff["sources_removed"] == []
    assert diff["sources_changed"] == [first.reference]


@pytest.mark.django_db
def test_normative_pdf_validation_and_alerts_are_idempotent(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    release, control = _catalog(author, "3")
    document = GuidingDocument.objects.create(
        code="PAD-01",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)

    valid = SimpleUploadedFile("standard.pdf", _passive_pdf_bytes())
    assert inspect_guiding_document_pdf(valid)[1] > 0
    active = SimpleUploadedFile("active.pdf", _active_pdf_bytes())
    with pytest.raises(ValidationError, match="active content"):
        inspect_guiding_document_pdf(active)
    with pytest.raises(ValidationError, match="publicizable"):
        prepare_draft(document, editor)
    client.force_login(editor)
    rejected_publication = client.post(
        reverse("management:publication-prepare", args=["GUIDING_DOCUMENT", document.pk]),
        follow=True,
    )
    assert rejected_publication.status_code == 200
    assert [(without_analysis(url), status) for url, status in rejected_publication.redirect_chain] == [
        (reverse("management:publication-list"), 302)
    ]
    assert (
        "Only an approved review of a publicizable guiding document can be prepared"
        in without_analysis_html(rejected_publication.content.decode())
    )

    notification_count = Notification.objects.count()
    email_job_count = BackgroundJob.objects.filter(job_type="notification.email").count()
    first = schedule_guiding_document_alerts()
    second = schedule_guiding_document_alerts()
    assert first["created"] >= 2
    assert second["created"] == 0
    assert Notification.objects.count() == notification_count + first["created"]
    assert (
        BackgroundJob.objects.filter(job_type="notification.email").count()
        == email_job_count + first["created"]
    )


@pytest.mark.django_db
def test_normative_api_enforces_source_and_segregated_approval(
    client,
    unit,
    other_unit,
    user_factory,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(author, "4")
    document = GuidingDocument.objects.create(
        code="DIR-API",
        kind="GUIDELINE",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    global_document = GuidingDocument.objects.create(
        code="DIR-GLOBAL",
        kind="GUIDELINE",
        owner=global_manager,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    payload = {
        "document": str(document.pk),
        "title": "Guideline created through the API",
        "summary": "Summary",
        "issuer": "iGovManager",
        "semver": "0.1.0-alpha.1",
        "reference": "DIR-API-1",
        "catalog_release": str(release.pk),
        "controls": [str(control.pk)],
        "source_kind": "LINK",
        "url": "https://example.gov/diretriz",
    }
    client.force_login(author)
    invalid = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        {**payload, "source_kind": "FILE"},
        content_type="application/json",
    )
    assert invalid.status_code == 400
    invalid_metadata = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        {**payload, "effective_from": "2026-02-02", "effective_to": "2026-02-01"},
        content_type="application/json",
    )
    assert invalid_metadata.status_code == 400
    # The API follows the web form's rules: at least one control, and an approval body in scope.
    without_controls = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        {**payload, "controls": []},
        content_type="application/json",
    )
    assert without_controls.status_code == 400
    assert "Select at least one SCF control." in without_controls.content.decode()
    foreign_body = GovernanceBody.objects.create(
        code="CGOV-OTHER", name="Other unit committee", unit=other_unit, mandate="Oversee another unit."
    )
    out_of_scope = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        {**payload, "approval_body": str(foreign_body.pk)},
        content_type="application/json",
    )
    assert out_of_scope.status_code == 400
    assert "approval_body" in out_of_scope.json()["error"]["detail"]
    created = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        payload,
        content_type="application/json",
    )
    assert created.status_code == 201
    revision_id = created.json()["id"]
    updated = client.patch(
        f"/api/v1/governance/guiding-documents/revisions/{revision_id}/",
        {"title": "Guideline updated through the API"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Guideline updated through the API"

    other_release, _ = _catalog(author, "9")
    mismatched_catalog = client.patch(
        f"/api/v1/governance/guiding-documents/revisions/{revision_id}/",
        {"catalog_release": str(other_release.pk)},
        content_type="application/json",
    )
    assert mismatched_catalog.status_code == 400
    assert GuidingDocumentRevision.objects.get(pk=revision_id).catalog_release_id == release.pk

    moved = client.patch(
        f"/api/v1/governance/guiding-documents/revisions/{revision_id}/",
        {"document": str(global_document.pk)},
        content_type="application/json",
    )
    assert moved.status_code == 400
    assert GuidingDocumentRevision.objects.get(pk=revision_id).document_id == document.pk
    submitted = client.post(
        f"/api/v1/governance/guiding-documents/revisions/{revision_id}/submit/",
        {"reviewer": approver.pk},
        content_type="application/json",
    )
    assert submitted.status_code == 200
    assert submitted.json()["content_hash"]
    assert (
        client.post(f"/api/v1/governance/guiding-documents/revisions/{revision_id}/approve/").status_code
        == 400
    )

    client.force_login(approver)
    approved = client.post(f"/api/v1/governance/guiding-documents/revisions/{revision_id}/approve/")
    assert approved.status_code == 200
    assert approved.json()["approved_by"] == approver.pk

    client.force_login(global_manager)
    moved_instrument = client.patch(
        f"/api/v1/governance/guiding-documents/{document.pk}/",
        {"unit": str(other_unit.pk), "owner": global_manager.pk},
        content_type="application/json",
    )
    assert moved_instrument.status_code == 400
    document.refresh_from_db()
    assert document.unit_id == unit.pk
    assert document.owner_id == author.pk

    client.force_login(approver)
    assert (
        client.patch(
            f"/api/v1/governance/guiding-documents/revisions/{revision_id}/",
            {"title": "Attempt"},
            content_type="application/json",
        ).status_code
        == 400
    )
    revoked = client.post(
        f"/api/v1/governance/guiding-documents/revisions/{revision_id}/revoke/",
        {"reason": "Guideline superseded."},
        content_type="application/json",
    )
    assert revoked.status_code == 200


@pytest.mark.django_db
def test_baseline_requirement_api_requires_source_revision(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, _ = _catalog(manager, "11")
    program = ComplianceProgram.objects.create(code="REQ-API", name="API requirements")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    client.force_login(manager)

    for payload in (
        {"baseline": str(baseline.pk), "classification": "MCR"},
        {
            "baseline": str(baseline.pk),
            "classification": "MCR",
            "source_revision": None,
        },
    ):
        response = client.post(
            "/api/v1/management/compliance/baseline-requirements/",
            payload,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "source_revision" in response.json()["error"]["detail"]


@pytest.mark.django_db
def test_only_one_normative_revision_can_be_approved(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "5")
    document = GuidingDocument.objects.create(
        code="POL-UNICA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    first = _draft_revision(document, release, control, author)
    GuidingDocumentRevision.objects.filter(pk=first.pk).update(state=GuidingDocumentRevisionState.REVOKED)
    second = _draft_revision(document, release, control, author, number=2)
    GuidingDocumentRevision.objects.filter(pk=first.pk).update(state=GuidingDocumentRevisionState.APPROVED)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            GuidingDocumentRevision.objects.filter(pk=second.pk).update(
                state=GuidingDocumentRevisionState.APPROVED
            )


@pytest.mark.django_db
def test_only_one_normative_revision_can_be_draft(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "13")
    document = GuidingDocument.objects.create(
        code="POL-DRAFT-UNICO",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    _draft_revision(document, release, control, author)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _draft_revision(document, release, control, author, number=2)


@pytest.mark.django_db
def test_older_normative_revision_cannot_replace_newer_approval(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "7")
    document = GuidingDocument.objects.create(
        code="POL-ORDER",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    first = _draft_revision(document, release, control, author)
    submit_revision(first, author, approver)
    GuidingDocumentRevision.objects.filter(pk=first.pk).update(state=GuidingDocumentRevisionState.SUPERSEDED)
    second = _draft_revision(document, release, control, author, number=2)
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    GuidingDocumentRevision.objects.filter(pk=first.pk).update(state=GuidingDocumentRevisionState.REVIEW)

    with pytest.raises(ValidationError, match="more recent"):
        approve_revision(first, approver)

    first.refresh_from_db()
    second.refresh_from_db()
    document.refresh_from_db()
    assert first.state == GuidingDocumentRevisionState.REVIEW
    assert second.state == GuidingDocumentRevisionState.APPROVED
    assert document.current_revision_id == second.pk


@pytest.mark.django_db
def test_management_creates_normative_revision(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "14")
    document = GuidingDocument.objects.create(
        code="PAD-WEB",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(author)
    revision_url = reverse("management:guiding-document-revision-create", args=[document.pk])
    form_page = without_analysis_html(client.get(revision_url).content.decode())
    assert 'data-multiple="true"' in form_page

    response = client.post(
        revision_url,
        {
            "title": "Standard created through the interface",
            "summary": "Summary",
            "issuer": "iGovManager",
            "semver": "0.1.0-alpha.1",
            "reference": "PAD-WEB-1",
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": GuidingDocumentSourceKind.LINK,
            "url": "https://example.gov/standard-web",
        },
    )

    assert response.status_code == 302
    revision = document.revisions.get()
    assert revision.revision == 1
    assert revision.state == GuidingDocumentRevisionState.DRAFT
    assert list(revision.controls.all()) == [control]


@pytest.mark.django_db
def test_management_rejects_invalid_pdf_without_server_error(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "6")
    document = GuidingDocument.objects.create(
        code="PAD-PDF",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(author)
    response = client.post(
        reverse("management:guiding-document-revision-create", args=[document.pk]),
        {
            "title": "Standard with file",
            "summary": "Summary",
            "issuer": "iGovManager",
            "semver": "0.1.0-alpha.1",
            "reference": "PAD-PDF-1",
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": GuidingDocumentSourceKind.FILE,
            "url": "",
            "file": SimpleUploadedFile("invalid.pdf", b"not a pdf"),
        },
    )

    assert response.status_code == 200
    assert "File signature does not match PDF" in without_analysis_html(response.content.decode())
    assert not document.revisions.exists()


@pytest.mark.django_db
def test_management_rejects_invalid_catalog_id_without_server_error(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(
        code="PAD-CATALOG",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(author)

    response = client.post(
        reverse("management:guiding-document-revision-create", args=[document.pk]),
        {
            "title": "Standard with invalid catalog",
            "summary": "Summary",
            "issuer": "iGovManager",
            "semver": "0.1.0-alpha.1",
            "reference": "PAD-CATALOG-1",
            "catalog_release": "not-a-uuid",
            "controls": [],
            "source_kind": GuidingDocumentSourceKind.LINK,
            "url": "https://example.gov/standard",
        },
    )

    assert response.status_code == 200
    assert "catalog_release" in response.context["form"].errors
    assert not document.revisions.exists()


@pytest.mark.django_db
def test_normative_api_deletes_draft_pdf_from_storage(
    client,
    unit,
    user_factory,
    tmp_path,
    django_capture_on_commit_callbacks,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "8")
    document = GuidingDocument.objects.create(
        code="PAD-DELETE",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(author)
    with override_settings(MEDIA_ROOT=tmp_path):
        created = client.post(
            "/api/v1/governance/guiding-documents/revisions/",
            {
                "document": str(document.pk),
                "title": "Disposable standard",
                "summary": "Summary",
                "issuer": "iGovManager",
                "semver": "0.1.0-alpha.1",
                "reference": "PAD-DELETE-1",
                "catalog_release": str(release.pk),
                "controls": [str(control.pk)],
                "source_kind": GuidingDocumentSourceKind.FILE,
                "file": SimpleUploadedFile("padrao.pdf", _passive_pdf_bytes()),
            },
        )
        assert created.status_code == 201
        revision = GuidingDocumentRevision.objects.get(pk=created.json()["id"])
        file_name = revision.file.name
        assert revision.file.storage.exists(file_name)

        with django_capture_on_commit_callbacks(execute=True):
            deleted = client.delete(f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/")

        assert deleted.status_code == 204
        assert not revision.file.storage.exists(file_name)
    # The detail page discards a draft too, and the document then takes a new revision.
    draft = _draft_revision(document, release, control, author)
    detail = reverse("management:guiding-document-detail", args=[document.pk])
    discard = reverse("management:guiding-document-revision-discard", args=[draft.pk])
    assert discard in client.get(detail).content.decode()
    assert client.post(discard).status_code == 302
    assert not document.revisions.exists()
    submitted = _draft_revision(document, release, control, author)
    submit_revision(submitted, author, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    assert (
        client.post(reverse("management:guiding-document-revision-discard", args=[submitted.pk])).status_code
        == 302
    )
    assert document.revisions.get() == submitted


@pytest.mark.django_db
def test_normative_alert_creation_rolls_back_when_queueing_fails(
    unit,
    user_factory,
    monkeypatch,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "7")
    document = GuidingDocument.objects.create(
        code="POL-ALERTA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    notification_count = Notification.objects.count()
    job_count = BackgroundJob.objects.count()

    def fail_enqueue(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(BackgroundJob, "enqueue", fail_enqueue)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        schedule_guiding_document_alerts()

    assert Notification.objects.count() == notification_count
    assert BackgroundJob.objects.count() == job_count
