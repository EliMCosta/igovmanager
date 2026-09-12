from __future__ import annotations

import hashlib
from datetime import timedelta
from io import BytesIO

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from compliance.forms import BaselineRequirementForm, ControlResponsibilityForm
from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceProgram,
    ControlCadence,
    ControlResponsibility,
    ResponsibilityKind,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    baseline_diff,
    create_next_baseline,
    rebuild_baseline_controls,
)
from core.models import (
    AccessRole,
    BackgroundJob,
    Capability,
    CapabilityCode,
    Notification,
    Role,
    RoleAssignment,
)
from governance.forms import GuidingDocumentForm, GuidingDocumentRevisionForm
from governance.models import (
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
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
    inspect_guiding_document_pdf,
    return_revision,
    revoke_revision,
    save_revision_source,
    schedule_guiding_document_alerts,
    submit_revision,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from governance.services.responsibilities import collect_open_responsibilities
from tests.planning_helpers import plan_execution


def _catalog(user, suffix="1"):
    release = SCFCatalogRelease.objects.create(
        version=f"2026.{suffix}",
        source_hash=suffix.zfill(64),
        source_name="scf.csv",
        imported_by=user,
        summary={},
    )
    domain = SCFDomain.objects.create(
        release=release,
        code="GOV",
        name="Governança",
        sort_order=1,
    )
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governança de segurança e resiliência",
        description="Definir responsabilidades.",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="As responsabilidades estão definidas?",
        weight=5,
        maturity_criteria={str(level): f"Nível {level}" for level in range(6)},
        content_hash=suffix.rjust(64, "f"),
    )
    return release, control


def _draft_revision(document, release, control, creator, *, number=1, title="Política GRC"):
    url = f"https://example.gov/normativo/{number}"
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=number,
        title=title,
        summary="Diretrizes de governança, riscos e conformidade.",
        issuer="Autoridade pública",
        reference=f"POL-{number}",
        jurisdiction="Brasil",
        published_on=timezone.localdate(),
        effective_from=timezone.localdate(),
        effective_to=timezone.localdate() + timedelta(days=365),
        next_review=timezone.localdate() + timedelta(days=10),
        catalog_release=release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url=url,
        mime_type="text/uri-list",
        source_sha256=hashlib.sha256(url.encode()).hexdigest(),
        created_by=creator,
    )
    revision.controls.add(control)
    return revision


def _passive_pdf_bytes():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    return output.getvalue()


def _active_pdf_bytes():
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /OpenAction 4 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
        b"<< /S /Java#53cript /JS (app.alert\\(1\\)) >>",
    ]
    content = bytearray(b"%PDF-1.7\n")
    offsets = [0]
    for index, value in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{index} 0 obj\n".encode())
        content.extend(value)
        content.extend(b"\nendobj\n")
    xref_offset = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(content)


@pytest.mark.django_db
def test_organization_and_decision_detail_respect_scope(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    body = GovernanceBody.objects.create(
        code="CGOV",
        name="Comitê de Governança",
        unit=unit,
        mandate="Dirigir e supervisionar o sistema GRC.",
        chair=manager,
    )
    body.members.add(manager)
    decision = GovernanceDecision.objects.create(
        reference="DEC-01",
        title="Aprovar estratégia GRC",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Estratégia aprovada.",
        rationale="Alinhamento ao SCF.",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=30),
        status=DecisionStatus.OPEN,
    )

    client.force_login(manager)
    organization = client.get(reverse("management:organization"))
    assert organization.status_code == 200
    assert "Comitê de Governança" in organization.content.decode()
    detail = client.get(reverse("management:decision-detail", args=[decision.pk]))
    assert detail.status_code == 200
    assert "Estratégia aprovada" in detail.content.decode()

    client.force_login(outsider)
    assert client.get(reverse("management:decision-detail", args=[decision.pk])).status_code == 404
    assert client.get(reverse("management:governance-body-edit", args=[body.pk])).status_code == 403


@pytest.mark.django_db
def test_rasci_is_scoped_hashed_immutable_and_copied(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    consulted = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    release, control = _catalog(manager)
    program = ComplianceProgram.objects.create(code="TIC", name="TIC", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    [item] = rebuild_baseline_controls(baseline)
    item.owner = manager
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.full_clean(exclude=["services", "processes", "contracts"])
    item.save()
    assert set(item.responsibilities.values_list("responsibility", flat=True)) == {"R", "A"}

    duplicate_a = ControlResponsibility(
        program_control=item,
        user=consulted,
        responsibility=ResponsibilityKind.ACCOUNTABLE,
    )
    with pytest.raises(ValidationError, match="exatamente um papel A"):
        duplicate_a.full_clean()
    outside_scope = ControlResponsibility(
        program_control=item,
        user=outsider,
        responsibility=ResponsibilityKind.INFORMED,
    )
    with pytest.raises(ValidationError, match="escopo"):
        outside_scope.full_clean()
    client.force_login(manager)
    added = client.post(
        reverse("compliance:control-responsibility-add", args=[item.pk]),
        {
            "user": str(consulted.pk),
            "responsibility": ResponsibilityKind.CONSULTED,
        },
    )
    assert added.status_code == 302
    consulted_assignment = item.responsibilities.get(
        user=consulted,
        responsibility=ResponsibilityKind.CONSULTED,
    )

    assert client.get(reverse("compliance:baseline-detail", args=[baseline.pk])).status_code == 200
    assert client.get(reverse("compliance:program-control-edit", args=[item.pk])).status_code == 200
    owner_responsibility = item.responsibilities.get(
        user=manager,
        responsibility=ResponsibilityKind.RESPONSIBLE,
    )
    protected_update = client.patch(
        f"/api/v1/conformidade/responsabilidades/{owner_responsibility.pk}/",
        {"responsibility": ResponsibilityKind.CONSULTED},
        content_type="application/json",
    )
    assert protected_update.status_code == 400
    owner_responsibility.refresh_from_db()
    assert owner_responsibility.responsibility == ResponsibilityKind.RESPONSIBLE

    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.snapshot_hash
    with pytest.raises(ValidationError, match="imutável"):
        consulted_assignment.delete()
    protected_remove = client.post(
        reverse("compliance:control-responsibility-remove", args=[consulted_assignment.pk])
    )
    assert protected_remove.status_code == 403
    assert ControlResponsibility.objects.filter(pk=consulted_assignment.pk).exists()

    next_baseline, warnings = create_next_baseline(program, release, manager)
    assert warnings == []
    next_item = next_baseline.controls.get(control__code="GOV-01")
    assert set(next_item.responsibilities.values_list("user_id", "responsibility")) == set(
        item.responsibilities.values_list("user_id", "responsibility")
    )


@pytest.mark.django_db(transaction=True)
def test_rasci_mutations_lock_the_baseline(user_factory, monkeypatch):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    consulted = user_factory(role=Role.VIEWER)
    release, control = _catalog(manager, "19")
    program = ComplianceProgram.objects.create(code="RASCI-LOCK", name="RASCI lock")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    lock_states = []
    select_for_update = BaselineRevision.objects.select_for_update

    def tracked_select_for_update(*args, **kwargs):
        lock_states.append(connection.in_atomic_block)
        return select_for_update(*args, **kwargs)

    monkeypatch.setattr(BaselineRevision.objects, "select_for_update", tracked_select_for_update)
    assignment = ControlResponsibility(
        program_control=item,
        user=consulted,
        responsibility=ResponsibilityKind.CONSULTED,
    )

    assignment.save()
    assignment.delete()

    assert lock_states == [True, True]


@pytest.mark.django_db
def test_next_baseline_omits_an_owner_who_became_invalid(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "16")
    program = ComplianceProgram.objects.create(code="OWNER-REV", name="Owner revision")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    item.owner = owner
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)

    owner.is_active = False
    owner.save(update_fields=["is_active"])

    next_baseline, warnings = create_next_baseline(program, release, manager)
    next_item = next_baseline.controls.get(control=control)

    assert next_item.owner is None
    assert not next_item.responsibilities.exists()
    assert any("Responsável de GOV-01 não foi copiado" in warning for warning in warnings)
    assert any("Responsabilidades inválidas de GOV-01" in warning for warning in warnings)


@pytest.mark.django_db
def test_dashboard_counts_inactive_and_out_of_scope_rasci_assignments(
    client,
    user_factory,
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    viewer = user_factory(role=Role.VIEWER)
    release, control = _catalog(manager, "17")
    program = ComplianceProgram.objects.create(code="RASCI-GAP", name="RASCI gap")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    item.owner = owner
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    client.force_login(viewer)

    dashboard_url = reverse("management:dashboard")
    assert (
        next(
            item["value"]
            for item in client.get(dashboard_url).context["domain_overview"][0]["items"]
            if item["label"] == "Lacunas RASCI"
        )
        == 0
    )

    owner.role_assignments.all().delete()
    assert (
        next(
            item["value"]
            for item in client.get(dashboard_url).context["domain_overview"][0]["items"]
            if item["label"] == "Lacunas RASCI"
        )
        == 1
    )

    owner.role_assignments.create(role=Role.VIEWER)
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    assert (
        next(
            item["value"]
            for item in client.get(dashboard_url).context["domain_overview"][0]["items"]
            if item["label"] == "Lacunas RASCI"
        )
        == 1
    )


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
    first = _draft_revision(document, release, control, author, title="Política GRC original")
    submit_revision(first, author, approver)
    with pytest.raises(ValidationError, match="revisor designado"):
        approve_revision(first, author)
    approve_revision(first, approver)
    first.refresh_from_db()
    assert first.state == GuidingDocumentRevisionState.APPROVED
    first.title = "Alteração indevida"
    with pytest.raises(ValidationError, match="imutáveis"):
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
        rationale="Obrigação institucional",
    )
    assert snapshot.title == "Política GRC original"
    assert list(snapshot.controls.values_list("code", flat=True)) == ["GOV-01"]

    client.force_login(author)
    assert client.get(reverse("management:guiding-document-list")).status_code == 200
    assert client.get(reverse("management:guiding-document-detail", args=[document.pk])).status_code == 200
    assert client.get(reverse("management:dashboard")).status_code == 200
    api_document = client.get(f"/api/v1/governanca/documentos-direcionadores/{document.pk}/")
    assert api_document.status_code == 200
    assert api_document.json()["current_status"] == GuidingDocumentRevisionState.APPROVED
    api_requirements = client.get("/api/v1/conformidade/requisitos-baseline/")
    assert api_requirements.status_code == 200
    assert api_requirements.json()["results"][0]["content_hash"] == first.content_hash

    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    public_url = reverse("public:guiding-document-detail", args=[document.slug])
    assert "Política GRC original" in client.get(public_url).content.decode()

    second = _draft_revision(
        document,
        release,
        control,
        author,
        number=2,
        title="Política GRC revisada",
    )
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    first.refresh_from_db()
    assert first.state == GuidingDocumentRevisionState.SUPERSEDED
    still_public = client.get(public_url)
    assert "Política GRC original" in still_public.content.decode()
    assert "Política GRC revisada" not in still_public.content.decode()

    revoke_revision(second, author, reason="Normativo substituído por nova orientação.")
    assert client.get(public_url).status_code == 404
    snapshot.refresh_from_db()
    assert snapshot.title == "Política GRC original"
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
        name="Revisor exclusivo de documentos direcionadores",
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
        name="Conselho Superior para o PEI",
        mandate="Aprovar o plano institucional.",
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
        title="Plano Estratégico Institucional",
        summary="Direciona os resultados institucionais.",
        issuer="Administração superior",
        reference="PEI-FLUXO-R1",
        jurisdiction="Institucional",
        approval_body=approval_body,
        published_on=today,
        effective_from=today,
        effective_to=today + timedelta(days=1460),
        next_review=today + timedelta(days=365),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-fluxo",
        created_by=author,
    )
    save_revision_source(revision, url=revision.url)

    with pytest.raises(ValidationError, match="ao menos um objetivo organizacional"):
        submit_revision(revision, author, reviewer)

    public_identity = InstitutionalObjective.objects.create(
        document=document,
        code="OEI-01",
    )
    public_objective = InstitutionalObjectiveVersion.objects.create(
        objective=public_identity,
        document_revision=revision,
        title="Elevar a qualidade dos serviços institucionais",
        description="Orientar a organização a resultados verificáveis.",
        expected_outcome="Serviços prioritários com qualidade demonstrada.",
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
        title="OEI-RESTRITO-NAO-PUBLICAR",
        description="CONTEUDO-INSTITUCIONAL-RESTRITO",
        expected_outcome="Resultado institucional restrito.",
        sort_order=20,
        visibility=PlanningVisibility.RESTRICTED,
    )

    submit_revision(revision, author, reviewer)
    revision.refresh_from_db()
    assert len(revision.content_hash) == 64
    public_objective.title = "Tentativa de alteração após submissão"
    with pytest.raises(ValidationError, match="revisão editável"):
        public_objective.save()
    with pytest.raises(ValidationError, match="revisor designado"):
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
            "title": "Elevar a qualidade dos serviços institucionais",
            "description": "Orientar a organização a resultados verificáveis.",
            "expected_outcome": ("Serviços prioritários com qualidade demonstrada."),
            "theme": "",
            "key_results": [],
            "sort_order": 10,
        },
        {
            "redacted": True,
            "marker": "Conteúdo não público omitido.",
            "sort_order": 20,
        },
    ]
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    public_response = client.get(reverse("public:guiding-document-detail", args=[document.slug]))
    assert public_response.status_code == 200
    public_body = public_response.content.decode()
    assert "Objetivos organizacionais" in public_body
    assert "Elevar a qualidade dos serviços institucionais" in public_body
    assert "Conteúdo não público omitido." in public_body
    assert restricted_objective.title not in public_body
    assert restricted_objective.description not in public_body

    release, _control = _catalog(author, "30")
    program = ComplianceProgram.objects.create(
        code="PEI-EXCLUSION",
        name="Exclusão de PEI da conformidade",
    )
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=author,
    )
    form = BaselineRequirementForm(baseline=baseline)
    assert revision not in form.fields["source_revision"].queryset
    with pytest.raises(ValidationError, match="não são requisitos de conformidade"):
        add_normative_requirement(baseline, revision, classification="MCR")

    client.force_login(author)
    identities = client.get("/api/v1/governanca/documentos-direcionadores/objetivos-institucionais/")
    versions = client.get("/api/v1/governanca/documentos-direcionadores/objetivos-institucionais-versoes/")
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
    assert client.get("/api/v1/governanca/documentos-direcionadores/").status_code == 200
    assert client.get("/api/v1/governanca/planejamento/objetivos-tic/").status_code == 200

    for legacy_url in (
        "/gestao/governanca/normativos/",
        "/normativos/",
        "/api/v1/governanca/normativos/",
        "/api/v1/governanca/normativos-revisoes/",
        "/gestao/governanca/planejamento/objetivos/",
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
        revoke_revision(revision, author, reason="Revogação concorrente de teste.")
        return payload

    monkeypatch.setattr(publication_service, "resource_payload", revoke_after_payload)
    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)

    with pytest.raises(ValidationError, match="revogada"):
        approve(publication, publisher)

    assert not publication.snapshots.exists()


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

    with pytest.raises(ValidationError, match="deixou de ser publicável"):
        approve(publication, publisher)

    assert not publication.snapshots.exists()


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

    revoke_revision(revision, author, reason="Revogação para validar a ordem dos bloqueios.")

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

    stale.title = "Alteração concorrente"
    with pytest.raises(ValidationError, match="submetidas"):
        stale.save()
    with pytest.raises(ValidationError, match="editáveis"):
        stale.delete()
    with pytest.raises(ValidationError, match="mapeamento SCF"):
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
    return_revision(revision, reviewer, reason="Complementar a justificativa normativa.")
    revision.refresh_from_db()
    revision.controls.clear()
    revision.controls.add(control)

    tasks = collect_open_responsibilities(submitter, raw_domain="documentos-direcionadores")["tasks"]

    assert [(item["url"], item["state"]) for item in tasks] == [
        (reverse("management:guiding-document-detail", args=[document.pk]), "Corrigir e reenviar")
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
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(title="Conteúdo adulterado")

    with pytest.raises(ValidationError, match="hash registrado"):
        approve_revision(revision, approver)


@pytest.mark.django_db
def test_normative_owner_without_permission_cannot_receive_or_read_document(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    release, control = _catalog(manager, "5")
    with pytest.raises(ValidationError, match="responsável deve atuar"):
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

    list_response = client.get(reverse("management:guiding-document-list"))
    assert list_response.status_code == 200
    assert "POL-OWNER" not in list_response.content.decode()
    assert client.get(reverse("management:guiding-document-detail", args=[document.pk])).status_code in {
        403,
        404,
    }
    assert client.get(f"/api/v1/governanca/documentos-direcionadores/{document.pk}/").status_code in {
        403,
        404,
    }
    assert client.get(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision.pk}/"
    ).status_code in {403, 404}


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
    program = ComplianceProgram.objects.create(code="REV", name="Revogada", unit=unit)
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
    revoke_revision(revision, author, reason="Fonte normativa revogada.")

    with pytest.raises(ValidationError, match="permanecer aprovadas"):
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
            "code": "POL-SEM-RESPONSAVEL",
            "kind": "POLICY",
            "unit": "",
            "owner": "",
            "visibility": GuidingDocumentVisibility.INTERNAL,
        }
    )

    assert not form.is_valid()
    assert "owner" in form.errors


@pytest.mark.django_db
def test_required_rasci_user_returns_form_error(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "14")
    program = ComplianceProgram.objects.create(code="RASCI-FORM", name="RASCI form")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    form = ControlResponsibilityForm(
        {"user": "", "responsibility": ResponsibilityKind.CONSULTED},
        program_control=item,
    )

    assert not form.is_valid()
    assert "user" in form.errors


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
            title="Padrão com PDF",
            summary="Resumo",
            issuer="GovTIC",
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
                "url": "https://example.gov/padrao",
            },
            instance=revision,
        )

        assert form.is_valid(), form.errors
        saved = form.save(commit=False)
        assert not saved.file
        assert saved.url == "https://example.gov/padrao"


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
    first = _draft_revision(document, release, control, author, title="Política original")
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
        title="Política revisada",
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

    valid = SimpleUploadedFile("norma.pdf", _passive_pdf_bytes())
    assert inspect_guiding_document_pdf(valid)[1] > 0
    active = SimpleUploadedFile("ativo.pdf", _active_pdf_bytes())
    with pytest.raises(ValidationError, match="conteúdo ativo"):
        inspect_guiding_document_pdf(active)
    with pytest.raises(ValidationError, match="publicável"):
        prepare_draft(document, editor)
    client.force_login(editor)
    rejected_publication = client.post(
        reverse("management:publication-prepare", args=["GUIDING_DOCUMENT", document.pk]),
        follow=True,
    )
    assert rejected_publication.status_code == 200
    assert (
        "Somente uma revisão aprovada de documento direcionador publicável pode ser preparada"
        in rejected_publication.content.decode()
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
        "title": "Diretriz criada pela API",
        "summary": "Resumo",
        "issuer": "GovTIC",
        "reference": "DIR-API-1",
        "catalog_release": str(release.pk),
        "controls": [str(control.pk)],
        "source_kind": "LINK",
        "url": "https://example.gov/diretriz",
    }
    client.force_login(author)
    invalid = client.post(
        "/api/v1/governanca/documentos-direcionadores/revisoes/",
        {**payload, "source_kind": "FILE"},
        content_type="application/json",
    )
    assert invalid.status_code == 400
    invalid_metadata = client.post(
        "/api/v1/governanca/documentos-direcionadores/revisoes/",
        {**payload, "effective_from": "2026-02-02", "effective_to": "2026-02-01"},
        content_type="application/json",
    )
    assert invalid_metadata.status_code == 400
    created = client.post(
        "/api/v1/governanca/documentos-direcionadores/revisoes/",
        payload,
        content_type="application/json",
    )
    assert created.status_code == 201
    revision_id = created.json()["id"]
    updated = client.patch(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/",
        {"title": "Diretriz atualizada pela API"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Diretriz atualizada pela API"

    other_release, _ = _catalog(author, "9")
    mismatched_catalog = client.patch(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/",
        {"catalog_release": str(other_release.pk)},
        content_type="application/json",
    )
    assert mismatched_catalog.status_code == 400
    assert GuidingDocumentRevision.objects.get(pk=revision_id).catalog_release_id == release.pk

    moved = client.patch(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/",
        {"document": str(global_document.pk)},
        content_type="application/json",
    )
    assert moved.status_code == 400
    assert GuidingDocumentRevision.objects.get(pk=revision_id).document_id == document.pk
    submitted = client.post(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/submit/",
        {"reviewer": approver.pk},
        content_type="application/json",
    )
    assert submitted.status_code == 200
    assert submitted.json()["content_hash"]
    assert (
        client.post(
            f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/approve/"
        ).status_code
        == 400
    )

    client.force_login(approver)
    approved = client.post(f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/approve/")
    assert approved.status_code == 200
    assert approved.json()["approved_by"] == approver.pk

    client.force_login(global_manager)
    moved_instrument = client.patch(
        f"/api/v1/governanca/documentos-direcionadores/{document.pk}/",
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
            f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/",
            {"title": "Tentativa"},
            content_type="application/json",
        ).status_code
        == 400
    )
    revoked = client.post(
        f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision_id}/revoke/",
        {"reason": "Diretriz substituída."},
        content_type="application/json",
    )
    assert revoked.status_code == 200


@pytest.mark.django_db
def test_baseline_requirement_api_requires_source_revision(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, _ = _catalog(manager, "11")
    program = ComplianceProgram.objects.create(code="REQ-API", name="Requisitos API")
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
            "/api/v1/conformidade/requisitos-baseline/",
            payload,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "source_revision" in response.json()["error"]["detail"]


@pytest.mark.django_db
def test_institutional_governance_body_api_updates_remain_scoped(
    client,
    unit,
    user_factory,
):
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    local_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-GLOBAL",
        name="Comitê Global",
        mandate="Governança institucional.",
        chair=global_manager,
    )

    client.force_login(global_manager)
    updated = client.patch(
        f"/api/v1/governanca/instancias/{body.pk}/",
        {"name": "Comitê Institucional"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    body.refresh_from_db()
    assert body.name == "Comitê Institucional"

    local_body = GovernanceBody.objects.create(
        code="CGOV-LOCAL",
        name="Comitê Local",
        unit=unit,
        mandate="Governança local.",
        chair=local_manager,
    )
    client.force_login(local_manager)
    promoted = client.patch(
        f"/api/v1/governanca/instancias/{local_body.pk}/",
        {"unit": None, "chair": global_manager.pk},
        content_type="application/json",
    )
    assert promoted.status_code == 403
    local_body.refresh_from_db()
    assert local_body.unit_id == unit.pk


@pytest.mark.django_db
def test_api_rejects_inactive_governance_bodies(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(manager, "8")
    body = GovernanceBody.objects.create(
        code="CGOV-INACTIVE",
        name="Comitê inativo",
        unit=unit,
        mandate="Instância encerrada.",
        chair=manager,
        active=False,
    )
    document = GuidingDocument.objects.create(
        code="POL-INACTIVE-BODY",
        kind="POLICY",
        unit=unit,
        owner=manager,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(manager)

    decision = client.post(
        "/api/v1/governanca/decisoes/",
        {
            "reference": "DEC-INACTIVE",
            "title": "Decisão inválida",
            "unit": str(unit.pk),
            "decision_body": str(body.pk),
            "decided_on": timezone.localdate().isoformat(),
            "decision": "Não deve ser registrada.",
            "rationale": "A instância está inativa.",
            "owner": manager.pk,
        },
        content_type="application/json",
    )
    assert decision.status_code == 400
    assert "decision_body" in decision.json()["error"]["detail"]

    revision = client.post(
        "/api/v1/governanca/documentos-direcionadores/revisoes/",
        {
            "document": str(document.pk),
            "title": "Política inválida",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "POL-INACTIVE-BODY-1",
            "approval_body": str(body.pk),
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": "LINK",
            "url": "https://example.gov/politica-invalida",
        },
        content_type="application/json",
    )
    assert revision.status_code == 400
    assert "approval_body" in revision.json()["error"]["detail"]


@pytest.mark.django_db
def test_governance_body_scope_change_validates_existing_members_and_decisions(
    client,
    unit,
    other_unit,
    user_factory,
):
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    local_member = user_factory(role=Role.VIEWER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-MEMBERS",
        name="Comitê com membros",
        unit=unit,
        mandate="Governança local.",
        chair=global_manager,
    )
    body.members.add(local_member)
    client.force_login(global_manager)

    member_move = client.patch(
        f"/api/v1/governanca/instancias/{body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert member_move.status_code == 400
    body.refresh_from_db()
    assert body.unit_id == unit.pk

    decision_body = GovernanceBody.objects.create(
        code="CGOV-DECISIONS",
        name="Comitê com decisões",
        unit=unit,
        mandate="Governança local.",
        chair=global_manager,
    )
    GovernanceDecision.objects.create(
        reference="DEC-SCOPE",
        title="Decisão local",
        unit=unit,
        decision_body=decision_body,
        decided_on=timezone.localdate(),
        decision="Permanecer no escopo.",
        rationale="Integridade referencial.",
        owner=global_manager,
    )

    decision_move = client.patch(
        f"/api/v1/governanca/instancias/{decision_body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert decision_move.status_code == 400
    decision_body.refresh_from_db()
    assert decision_body.unit_id == unit.pk

    protected_delete = client.delete(f"/api/v1/governanca/instancias/{decision_body.pk}/")
    assert protected_delete.status_code == 400
    assert GovernanceBody.objects.filter(pk=decision_body.pk).exists()


@pytest.mark.django_db
def test_governance_body_scope_change_validates_normative_revisions(
    client,
    unit,
    other_unit,
    user_factory,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(author, "12")
    body = GovernanceBody.objects.create(
        code="CGOV-NORMATIVES",
        name="Comitê de normativos",
        unit=unit,
        mandate="Aprovar normativos locais.",
        chair=author,
    )
    document = GuidingDocument.objects.create(
        code="POL-BODY-SCOPE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    revision.approval_body = body
    revision.save()
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    client.force_login(author)

    response = client.patch(
        f"/api/v1/governanca/instancias/{body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert response.status_code == 400
    body.refresh_from_db()
    assert body.unit_id == unit.pk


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

    with pytest.raises(ValidationError, match="mais recente"):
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
    form_page = client.get(revision_url).content.decode()
    assert 'data-multiple="true"' in form_page

    response = client.post(
        revision_url,
        {
            "title": "Padrão criado pela interface",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "PAD-WEB-1",
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": GuidingDocumentSourceKind.LINK,
            "url": "https://example.gov/padrao-web",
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
            "title": "Padrão com arquivo",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "PAD-PDF-1",
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": GuidingDocumentSourceKind.FILE,
            "url": "",
            "file": SimpleUploadedFile("invalido.pdf", b"nao e um pdf"),
        },
    )

    assert response.status_code == 200
    assert "A assinatura do arquivo não corresponde a PDF" in response.content.decode()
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
            "title": "Padrão com catálogo inválido",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "PAD-CATALOG-1",
            "catalog_release": "not-a-uuid",
            "controls": [],
            "source_kind": GuidingDocumentSourceKind.LINK,
            "url": "https://example.gov/padrao",
        },
    )

    assert response.status_code == 200
    assert "catalog_release" in response.context["form"].errors
    assert not document.revisions.exists()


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
    assert document.code in response.content.decode()


@pytest.mark.django_db
def test_scf_catalog_is_listed_as_a_framework_normative(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, _ = _catalog(manager, "26")
    client.force_login(manager)

    response = client.get(reverse("management:guiding-document-list"), {"kind": "FRAMEWORK"})

    assert response.status_code == 200
    content = response.content.decode()
    assert (
        f'<td><a href="{reverse("compliance:catalog-list")}">SCF</a>'
        '<small class="d-block text-muted">Catálogo SCF</small></td>'
        "<td>Framework</td>"
        f'<td><a href="{reverse("compliance:catalog-detail", args=[release.pk])}">'
        f"SCF {release.version}</a></td>"
    ) in content
    assert "Nenhum documento direcionador encontrado." not in content

    catalog_link = f'href="{reverse("compliance:catalog-list")}"'
    assert (
        catalog_link
        in client.get(reverse("management:guiding-document-list"), {"q": "Catálogo SCF"}).content.decode()
    )
    assert (
        catalog_link
        in client.get(reverse("management:guiding-document-list"), {"q": release.version}).content.decode()
    )
    assert (
        catalog_link
        not in client.get(reverse("management:guiding-document-list"), {"kind": "POLICY"}).content.decode()
    )
    assert (
        catalog_link
        not in client.get(reverse("management:guiding-document-list"), {"status": "DRAFT"}).content.decode()
    )
    assert (
        catalog_link
        not in client.get(reverse("management:guiding-document-list"), {"q": "LGPD"}).content.decode()
    )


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
            "/api/v1/governanca/documentos-direcionadores/revisoes/",
            {
                "document": str(document.pk),
                "title": "Padrão descartável",
                "summary": "Resumo",
                "issuer": "GovTIC",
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
            deleted = client.delete(f"/api/v1/governanca/documentos-direcionadores/revisoes/{revision.pk}/")

        assert deleted.status_code == 204
        assert not revision.file.storage.exists(file_name)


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
        raise RuntimeError("fila indisponível")

    monkeypatch.setattr(BackgroundJob, "enqueue", fail_enqueue)
    with pytest.raises(RuntimeError, match="fila indisponível"):
        schedule_guiding_document_alerts()

    assert Notification.objects.count() == notification_count
    assert BackgroundJob.objects.count() == job_count
