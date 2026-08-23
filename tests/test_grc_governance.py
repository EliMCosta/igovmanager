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

from compliance.forms import ControlResponsibilityForm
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
from core.models import BackgroundJob, Notification, Role
from governance.forms import NormativeInstrumentForm, NormativeRevisionForm
from governance.models import (
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    NormativeSourceKind,
    NormativeVisibility,
    PublicationState,
)
from governance.services import publication as publication_service
from governance.services.dashboard import build_personal_tasks
from governance.services.normatives import (
    approve_revision,
    inspect_normative_pdf,
    return_revision,
    revoke_revision,
    schedule_normative_alerts,
    submit_revision,
)
from governance.services.publication import approve, prepare_draft, submit_for_review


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
        content_hash=("f" * 63) + suffix,
    )
    return release, control


def _draft_revision(instrument, release, control, creator, *, number=1, title="Política GRC"):
    url = f"https://example.gov/normativo/{number}"
    revision = NormativeRevision.objects.create(
        instrument=instrument,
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
        source_kind=NormativeSourceKind.LINK,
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
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode()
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
    consulted = user_factory(role=Role.VIEWER, unit=unit)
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
    owner = user_factory(role=Role.VIEWER)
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
    owner = user_factory(role=Role.VIEWER)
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
    activate_baseline(baseline, manager)
    client.force_login(viewer)

    dashboard_url = reverse("management:governance-dashboard")
    assert client.get(dashboard_url).context["summary"]["rasci_gaps"] == 0

    owner.role_assignments.all().delete()
    assert client.get(dashboard_url).context["summary"]["rasci_gaps"] == 1

    owner.role_assignments.create(role=Role.VIEWER)
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    assert client.get(dashboard_url).context["summary"]["rasci_gaps"] == 1


@pytest.mark.django_db
def test_normative_flow_snapshot_and_selective_publication(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    release, control = _catalog(author, "2")
    instrument = NormativeInstrument.objects.create(
        code="POL-GRC",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.PUBLISHABLE,
    )
    first = _draft_revision(instrument, release, control, author, title="Política GRC original")
    submit_revision(first, author, approver)
    with pytest.raises(ValidationError, match="revisor designado"):
        approve_revision(first, author)
    approve_revision(first, approver)
    first.refresh_from_db()
    assert first.state == NormativeRevisionState.APPROVED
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
    assert client.get(reverse("management:normative-list")).status_code == 200
    assert client.get(reverse("management:normative-detail", args=[instrument.pk])).status_code == 200
    assert client.get(reverse("management:governance-dashboard")).status_code == 200
    api_instrument = client.get(f"/api/v1/governanca/normativos/{instrument.pk}/")
    assert api_instrument.status_code == 200
    assert api_instrument.json()["current_status"] == NormativeRevisionState.APPROVED
    api_requirements = client.get("/api/v1/conformidade/requisitos-baseline/")
    assert api_requirements.status_code == 200
    assert api_requirements.json()["results"][0]["content_hash"] == first.content_hash

    publication = prepare_draft(instrument, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    public_url = reverse("public:normative-detail", args=[instrument.slug])
    assert "Política GRC original" in client.get(public_url).content.decode()

    second = _draft_revision(
        instrument,
        release,
        control,
        author,
        number=2,
        title="Política GRC revisada",
    )
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    first.refresh_from_db()
    assert first.state == NormativeRevisionState.SUPERSEDED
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
    instrument = NormativeInstrument.objects.create(
        code="POL-REVOKE-RACE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.PUBLISHABLE,
    )
    revision = _draft_revision(instrument, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    original_resource_payload = publication_service.resource_payload

    def revoke_after_payload(resource):
        payload = original_resource_payload(resource)
        revoke_revision(revision, author, reason="Revogação concorrente de teste.")
        return payload

    monkeypatch.setattr(publication_service, "resource_payload", revoke_after_payload)
    publication = prepare_draft(instrument, editor)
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
    instrument = NormativeInstrument.objects.create(
        code="POL-SUPERSEDED-DRAFT",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.PUBLISHABLE,
    )
    first = _draft_revision(instrument, release, control, author)
    submit_revision(first, author, approver)
    approve_revision(first, approver)
    publication = prepare_draft(instrument, editor)
    submit_for_review(publication, editor, publisher)

    second = _draft_revision(instrument, release, control, author, number=2)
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
    instrument = NormativeInstrument.objects.create(
        code="POL-REVOKE-LOCKS",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)

    lock_order = []
    instrument_select_for_update = NormativeInstrument.objects.select_for_update
    revision_select_for_update = NormativeRevision.objects.select_for_update

    def lock_instrument(*args, **kwargs):
        lock_order.append("instrument")
        return instrument_select_for_update(*args, **kwargs)

    def lock_revision(*args, **kwargs):
        lock_order.append("revision")
        return revision_select_for_update(*args, **kwargs)

    monkeypatch.setattr(NormativeInstrument.objects, "select_for_update", lock_instrument)
    monkeypatch.setattr(NormativeRevision.objects, "select_for_update", lock_revision)

    revoke_revision(revision, author, reason="Revogação para validar a ordem dos bloqueios.")

    assert lock_order == ["instrument", "revision"]


@pytest.mark.django_db
def test_submitted_normative_revision_rejects_stale_mutation_and_delete(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "3")
    instrument = NormativeInstrument.objects.create(
        code="POL-IMMUTABLE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
    stale = NormativeRevision.objects.get(pk=revision.pk)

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
    instrument = NormativeInstrument.objects.create(
        code="POL-RETURN-TASK",
        kind="POLICY",
        unit=unit,
        owner=creator,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, creator)
    submit_revision(revision, submitter, reviewer)
    return_revision(revision, reviewer, reason="Complementar a justificativa normativa.")
    revision.refresh_from_db()
    revision.controls.clear()
    revision.controls.add(control)

    tasks = build_personal_tasks(submitter, raw_domain="normativos")["tasks"]

    assert [(item["url"], item["state"]) for item in tasks] == [
        (reverse("management:normative-detail", args=[instrument.pk]), "Corrigir e reenviar")
    ]


@pytest.mark.django_db
def test_normative_approval_rejects_content_hash_mismatch(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "4")
    instrument = NormativeInstrument.objects.create(
        code="POL-HASH",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
    submit_revision(revision, author, approver)
    NormativeRevision.objects.filter(pk=revision.pk).update(title="Conteúdo adulterado")

    with pytest.raises(ValidationError, match="hash registrado"):
        approve_revision(revision, approver)


@pytest.mark.django_db
def test_normative_owner_can_read_without_governance_read_role(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    release, control = _catalog(manager, "5")
    instrument = NormativeInstrument.objects.create(
        code="POL-OWNER",
        kind="POLICY",
        unit=unit,
        owner=owner,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, manager)
    client.force_login(owner)

    list_response = client.get(reverse("management:normative-list"))
    assert list_response.status_code == 200
    assert "POL-OWNER" in list_response.content.decode()
    assert client.get(reverse("management:normative-detail", args=[instrument.pk])).status_code == 200
    assert client.get(f"/api/v1/governanca/normativos/{instrument.pk}/").status_code == 200
    revisions = client.get("/api/v1/governanca/normativos-revisoes/")
    assert revisions.status_code == 200
    assert str(revision.pk) in {item["id"] for item in revisions.json()["results"]}


@pytest.mark.django_db
def test_baseline_activation_rejects_revoked_normative_requirement(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "13")
    instrument = NormativeInstrument.objects.create(
        code="POL-REVOGADA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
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
        activate_baseline(baseline, author)

    baseline.refresh_from_db()
    assert baseline.state == "DRAFT"


@pytest.mark.django_db(transaction=True)
def test_baseline_activation_locks_normative_requirements(unit, user_factory, monkeypatch):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "21")
    instrument = NormativeInstrument.objects.create(
        code="POL-BASELINE-LOCK",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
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
    select_for_update = NormativeRevision.objects.select_for_update

    def tracked_select_for_update(*args, **kwargs):
        lock_states.append(connection.in_atomic_block)
        return select_for_update(*args, **kwargs)

    monkeypatch.setattr(NormativeRevision.objects, "select_for_update", tracked_select_for_update)

    activate_baseline(baseline, author)

    assert lock_states == [True]


@pytest.mark.django_db
def test_required_normative_owner_returns_form_error():
    form = NormativeInstrumentForm(
        {
            "code": "POL-SEM-RESPONSAVEL",
            "kind": "POLICY",
            "unit": "",
            "owner": "",
            "visibility": NormativeVisibility.INTERNAL,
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
    instrument = NormativeInstrument.objects.create(
        code="PAD-TROCA-FONTE",
        kind="STANDARD",
        owner=manager,
        visibility=NormativeVisibility.INTERNAL,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        revision = NormativeRevision.objects.create(
            instrument=instrument,
            revision=1,
            title="Padrão com PDF",
            summary="Resumo",
            issuer="GovTIC",
            reference="PAD-TROCA-FONTE-1",
            catalog_release=release,
            source_kind=NormativeSourceKind.FILE,
            file=SimpleUploadedFile("existing.pdf", _passive_pdf_bytes()),
            original_name="existing.pdf",
            mime_type="application/pdf",
            size=100,
            source_sha256="a" * 64,
            created_by=manager,
        )
        revision.controls.add(control)
        form = NormativeRevisionForm(
            {
                "title": revision.title,
                "summary": revision.summary,
                "issuer": revision.issuer,
                "reference": revision.reference,
                "catalog_release": str(release.pk),
                "controls": [str(control.pk)],
                "source_kind": NormativeSourceKind.LINK,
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

    form = NormativeRevisionForm(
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
    instrument = NormativeInstrument.objects.create(
        code="POL-DIFF",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    first = _draft_revision(instrument, release, control, author, title="Política original")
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
        instrument,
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
    instrument = NormativeInstrument.objects.create(
        code="PAD-01",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)

    valid = SimpleUploadedFile("norma.pdf", _passive_pdf_bytes())
    assert inspect_normative_pdf(valid)[1] > 0
    active = SimpleUploadedFile("ativo.pdf", _active_pdf_bytes())
    with pytest.raises(ValidationError, match="conteúdo ativo"):
        inspect_normative_pdf(active)
    with pytest.raises(ValidationError, match="publicável"):
        prepare_draft(instrument, editor)
    client.force_login(editor)
    rejected_publication = client.post(
        reverse("management:publication-prepare", args=["NORMATIVE", instrument.pk]),
        follow=True,
    )
    assert rejected_publication.status_code == 200
    assert (
        "Somente uma revisão aprovada de normativo publicável pode ser preparada"
        in rejected_publication.content.decode()
    )

    notification_count = Notification.objects.count()
    email_job_count = BackgroundJob.objects.filter(job_type="notification.email").count()
    first = schedule_normative_alerts()
    second = schedule_normative_alerts()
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
    instrument = NormativeInstrument.objects.create(
        code="DIR-API",
        kind="GUIDELINE",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    global_instrument = NormativeInstrument.objects.create(
        code="DIR-GLOBAL",
        kind="GUIDELINE",
        owner=global_manager,
        visibility=NormativeVisibility.INTERNAL,
    )
    payload = {
        "instrument": str(instrument.pk),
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
        "/api/v1/governanca/normativos-revisoes/",
        {**payload, "source_kind": "FILE"},
        content_type="application/json",
    )
    assert invalid.status_code == 400
    invalid_metadata = client.post(
        "/api/v1/governanca/normativos-revisoes/",
        {**payload, "effective_from": "2026-02-02", "effective_to": "2026-02-01"},
        content_type="application/json",
    )
    assert invalid_metadata.status_code == 400
    created = client.post(
        "/api/v1/governanca/normativos-revisoes/",
        payload,
        content_type="application/json",
    )
    assert created.status_code == 201
    revision_id = created.json()["id"]
    updated = client.patch(
        f"/api/v1/governanca/normativos-revisoes/{revision_id}/",
        {"title": "Diretriz atualizada pela API"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Diretriz atualizada pela API"

    other_release, _ = _catalog(author, "9")
    mismatched_catalog = client.patch(
        f"/api/v1/governanca/normativos-revisoes/{revision_id}/",
        {"catalog_release": str(other_release.pk)},
        content_type="application/json",
    )
    assert mismatched_catalog.status_code == 400
    assert NormativeRevision.objects.get(pk=revision_id).catalog_release_id == release.pk

    moved = client.patch(
        f"/api/v1/governanca/normativos-revisoes/{revision_id}/",
        {"instrument": str(global_instrument.pk)},
        content_type="application/json",
    )
    assert moved.status_code == 400
    assert NormativeRevision.objects.get(pk=revision_id).instrument_id == instrument.pk
    submitted = client.post(
        f"/api/v1/governanca/normativos-revisoes/{revision_id}/submit/",
        {"reviewer": approver.pk},
        content_type="application/json",
    )
    assert submitted.status_code == 200
    assert submitted.json()["content_hash"]
    assert client.post(f"/api/v1/governanca/normativos-revisoes/{revision_id}/approve/").status_code == 400

    client.force_login(approver)
    approved = client.post(f"/api/v1/governanca/normativos-revisoes/{revision_id}/approve/")
    assert approved.status_code == 200
    assert approved.json()["approved_by"] == approver.pk

    client.force_login(global_manager)
    moved_instrument = client.patch(
        f"/api/v1/governanca/normativos/{instrument.pk}/",
        {"unit": str(other_unit.pk), "owner": global_manager.pk},
        content_type="application/json",
    )
    assert moved_instrument.status_code == 400
    instrument.refresh_from_db()
    assert instrument.unit_id == unit.pk
    assert instrument.owner_id == author.pk

    client.force_login(approver)
    assert (
        client.patch(
            f"/api/v1/governanca/normativos-revisoes/{revision_id}/",
            {"title": "Tentativa"},
            content_type="application/json",
        ).status_code
        == 400
    )
    revoked = client.post(
        f"/api/v1/governanca/normativos-revisoes/{revision_id}/revoke/",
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
    instrument = NormativeInstrument.objects.create(
        code="POL-INACTIVE-BODY",
        kind="POLICY",
        unit=unit,
        owner=manager,
        visibility=NormativeVisibility.INTERNAL,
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
        "/api/v1/governanca/normativos-revisoes/",
        {
            "instrument": str(instrument.pk),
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

    protected_delete = client.delete(
        f"/api/v1/governanca/instancias/{decision_body.pk}/"
    )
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
    instrument = NormativeInstrument.objects.create(
        code="POL-BODY-SCOPE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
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
    instrument = NormativeInstrument.objects.create(
        code="POL-UNICA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    first = _draft_revision(instrument, release, control, author)
    NormativeRevision.objects.filter(pk=first.pk).update(state=NormativeRevisionState.REVOKED)
    second = _draft_revision(instrument, release, control, author, number=2)
    NormativeRevision.objects.filter(pk=first.pk).update(state=NormativeRevisionState.APPROVED)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            NormativeRevision.objects.filter(pk=second.pk).update(
                state=NormativeRevisionState.APPROVED
            )


@pytest.mark.django_db
def test_only_one_normative_revision_can_be_draft(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "13")
    instrument = NormativeInstrument.objects.create(
        code="POL-DRAFT-UNICO",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    _draft_revision(instrument, release, control, author)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _draft_revision(instrument, release, control, author, number=2)


@pytest.mark.django_db
def test_older_normative_revision_cannot_replace_newer_approval(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "7")
    instrument = NormativeInstrument.objects.create(
        code="POL-ORDER",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    first = _draft_revision(instrument, release, control, author)
    submit_revision(first, author, approver)
    NormativeRevision.objects.filter(pk=first.pk).update(state=NormativeRevisionState.SUPERSEDED)
    second = _draft_revision(instrument, release, control, author, number=2)
    submit_revision(second, author, approver)
    approve_revision(second, approver)
    NormativeRevision.objects.filter(pk=first.pk).update(state=NormativeRevisionState.REVIEW)

    with pytest.raises(ValidationError, match="mais recente"):
        approve_revision(first, approver)

    first.refresh_from_db()
    second.refresh_from_db()
    instrument.refresh_from_db()
    assert first.state == NormativeRevisionState.REVIEW
    assert second.state == NormativeRevisionState.APPROVED
    assert instrument.current_revision_id == second.pk


@pytest.mark.django_db
def test_management_creates_normative_revision(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "14")
    instrument = NormativeInstrument.objects.create(
        code="PAD-WEB",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    client.force_login(author)
    revision_url = reverse("management:normative-revision-create", args=[instrument.pk])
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
            "source_kind": NormativeSourceKind.LINK,
            "url": "https://example.gov/padrao-web",
        },
    )

    assert response.status_code == 302
    revision = instrument.revisions.get()
    assert revision.revision == 1
    assert revision.state == NormativeRevisionState.DRAFT
    assert list(revision.controls.all()) == [control]


@pytest.mark.django_db
def test_management_rejects_invalid_pdf_without_server_error(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "6")
    instrument = NormativeInstrument.objects.create(
        code="PAD-PDF",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    client.force_login(author)
    response = client.post(
        reverse("management:normative-revision-create", args=[instrument.pk]),
        {
            "title": "Padrão com arquivo",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "PAD-PDF-1",
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": NormativeSourceKind.FILE,
            "url": "",
            "file": SimpleUploadedFile("invalido.pdf", b"nao e um pdf"),
        },
    )

    assert response.status_code == 200
    assert "A assinatura do arquivo não corresponde a PDF" in response.content.decode()
    assert not instrument.revisions.exists()


@pytest.mark.django_db
def test_management_rejects_invalid_catalog_id_without_server_error(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    instrument = NormativeInstrument.objects.create(
        code="PAD-CATALOG",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    client.force_login(author)

    response = client.post(
        reverse("management:normative-revision-create", args=[instrument.pk]),
        {
            "title": "Padrão com catálogo inválido",
            "summary": "Resumo",
            "issuer": "GovTIC",
            "reference": "PAD-CATALOG-1",
            "catalog_release": "not-a-uuid",
            "controls": [],
            "source_kind": NormativeSourceKind.LINK,
            "url": "https://example.gov/padrao",
        },
    )

    assert response.status_code == 200
    assert "catalog_release" in response.context["form"].errors
    assert not instrument.revisions.exists()


@pytest.mark.django_db
def test_normative_list_filters_by_any_revision_state(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "10")
    instrument = NormativeInstrument.objects.create(
        code="PAD-DRAFT-FILTER",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    _draft_revision(instrument, release, control, author)
    client.force_login(author)

    response = client.get(reverse("management:normative-list"), {"status": "DRAFT"})

    assert response.status_code == 200
    assert instrument.code in response.content.decode()


@pytest.mark.django_db
def test_scf_catalog_is_listed_as_a_framework_normative(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, _ = _catalog(manager, "26")
    client.force_login(manager)

    response = client.get(reverse("management:normative-list"), {"kind": "FRAMEWORK"})

    assert response.status_code == 200
    content = response.content.decode()
    assert (
        f'<td><a href="{reverse("compliance:catalog-list")}">SCF</a>'
        '<small class="d-block text-muted">Catálogo SCF</small></td>'
        "<td>Framework</td>"
        f'<td><a href="{reverse("compliance:catalog-detail", args=[release.pk])}">'
        f"SCF {release.version}</a></td>"
    ) in content
    assert "Nenhum normativo encontrado." not in content

    catalog_link = f'href="{reverse("compliance:catalog-list")}"'
    assert catalog_link in client.get(
        reverse("management:normative-list"), {"q": "Catálogo SCF"}
    ).content.decode()
    assert catalog_link in client.get(
        reverse("management:normative-list"), {"q": release.version}
    ).content.decode()
    assert catalog_link not in client.get(
        reverse("management:normative-list"), {"kind": "POLICY"}
    ).content.decode()
    assert catalog_link not in client.get(
        reverse("management:normative-list"), {"status": "DRAFT"}
    ).content.decode()
    assert catalog_link not in client.get(
        reverse("management:normative-list"), {"q": "LGPD"}
    ).content.decode()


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
    instrument = NormativeInstrument.objects.create(
        code="PAD-DELETE",
        kind="STANDARD",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    client.force_login(author)
    with override_settings(MEDIA_ROOT=tmp_path):
        created = client.post(
            "/api/v1/governanca/normativos-revisoes/",
            {
                "instrument": str(instrument.pk),
                "title": "Padrão descartável",
                "summary": "Resumo",
                "issuer": "GovTIC",
                "reference": "PAD-DELETE-1",
                "catalog_release": str(release.pk),
                "controls": [str(control.pk)],
                "source_kind": NormativeSourceKind.FILE,
                "file": SimpleUploadedFile("padrao.pdf", _passive_pdf_bytes()),
            },
        )
        assert created.status_code == 201
        revision = NormativeRevision.objects.get(pk=created.json()["id"])
        file_name = revision.file.name
        assert revision.file.storage.exists(file_name)

        with django_capture_on_commit_callbacks(execute=True):
            deleted = client.delete(
                f"/api/v1/governanca/normativos-revisoes/{revision.pk}/"
            )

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
    instrument = NormativeInstrument.objects.create(
        code="POL-ALERTA",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=NormativeVisibility.INTERNAL,
    )
    revision = _draft_revision(instrument, release, control, author)
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    notification_count = Notification.objects.count()
    job_count = BackgroundJob.objects.count()

    def fail_enqueue(*args, **kwargs):
        raise RuntimeError("fila indisponível")

    monkeypatch.setattr(BackgroundJob, "enqueue", fail_enqueue)
    with pytest.raises(RuntimeError, match="fila indisponível"):
        schedule_normative_alerts()

    assert Notification.objects.count() == notification_count
    assert BackgroundJob.objects.count() == job_count
