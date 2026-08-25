from __future__ import annotations

import hashlib
import mimetypes
import zipfile
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import transaction

from compliance.models import (
    CampaignStatus,
    ControlAssessment,
    EvidenceArtifact,
    EvidenceKind,
    FindingAction,
    FindingActionStatus,
)
from compliance.permissions import can_handle_finding_action

MAX_EVIDENCE_SIZE = 20 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".csv", ".xlsx", ".docx"}
MIME_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def inspect_evidence_file(upload) -> tuple[str, int, str, str]:
    name = Path(upload.name).name
    extension = Path(name).suffix.casefold()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValidationError("Formato não permitido. Use PDF, PNG, JPEG, TXT, CSV, XLSX ou DOCX.")
    size = getattr(upload, "size", None)
    if size is None:
        upload.seek(0, 2)
        size = upload.tell()
    if size <= 0:
        raise ValidationError("O arquivo de evidência está vazio.")
    if size > MAX_EVIDENCE_SIZE:
        raise ValidationError("O arquivo de evidência excede o limite de 20 MiB.")
    upload.seek(0)
    content = upload.read()
    upload.seek(0)
    size = len(content)
    if size > MAX_EVIDENCE_SIZE:
        raise ValidationError("O arquivo de evidência excede o limite de 20 MiB.")
    if content.startswith((b"MZ", b"\x7fELF")):
        raise ValidationError("Arquivos executáveis não são aceitos como evidência.")
    if extension == ".pdf" and not content.startswith(b"%PDF-"):
        raise ValidationError("A assinatura do arquivo não corresponde a PDF.")
    if extension == ".pdf" and any(
        marker in content for marker in (b"/JavaScript", b"/Launch", b"/EmbeddedFile")
    ):
        raise ValidationError("PDFs com conteúdo ativo ou arquivos incorporados não são aceitos.")
    if extension == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValidationError("A assinatura do arquivo não corresponde a PNG.")
    if extension in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise ValidationError("A assinatura do arquivo não corresponde a JPEG.")
    if extension in {".txt", ".csv"}:
        if b"\x00" in content:
            raise ValidationError("O arquivo de texto contém dados binários.")
        try:
            content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValidationError("Arquivos TXT e CSV devem usar codificação UTF-8.") from exc
        if content.lstrip().startswith(b"#!"):
            raise ValidationError("Scripts executáveis não são aceitos como evidência de texto.")
    if extension in {".xlsx", ".docx"}:
        try:
            with zipfile.ZipFile(upload) as archive:
                names = {item.casefold() for item in archive.namelist()}
                if any(
                    name.endswith((".exe", ".dll", ".com", ".bat", ".cmd", ".js", ".vbs"))
                    or "vbaproject.bin" in name
                    or "/embeddings/" in name
                    or name.endswith(".bin")
                    for name in names
                ):
                    raise ValidationError("O documento contém conteúdo executável ou macro.")
                required = "xl/workbook.xml" if extension == ".xlsx" else "word/document.xml"
                if required not in names or "[content_types].xml" not in names:
                    raise ValidationError("A estrutura interna do documento não corresponde ao formato.")
        except zipfile.BadZipFile as exc:
            raise ValidationError("A assinatura do documento Office é inválida.") from exc
        finally:
            upload.seek(0)
    mime = MIME_BY_EXTENSION.get(extension) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return name, size, mime, hashlib.sha256(content).hexdigest()


@transaction.atomic
def create_evidence(
    *,
    actor,
    program,
    assessment,
    title,
    description="",
    upload=None,
    url="",
    erl_code="",
    shared=False,
    test_execution=None,
    supersedes=None,
):
    if assessment.executor_id != actor.pk:
        raise ValidationError("Somente o executor designado pode adicionar evidências.")
    if upload:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
        kind = EvidenceKind.FILE
    elif url:
        original_name, size, mime_type, digest = (
            "",
            0,
            "text/uri-list",
            hashlib.sha256(url.encode()).hexdigest(),
        )
        kind = EvidenceKind.LINK
    else:
        raise ValidationError("Informe um arquivo ou link para a evidência.")
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self",))
        .select_related("campaign__program", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.executor_id != actor.pk:
        raise ValidationError("Somente o executor designado pode adicionar evidências.")
    if assessment.campaign.program_id != program.pk:
        raise ValidationError("A avaliação deve pertencer ao programa informado.")
    item = EvidenceArtifact(
        program=program,
        assessment=assessment,
        test_execution=test_execution,
        kind=kind,
        title=title,
        description=description,
        url=url,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        erl_code=erl_code,
        shared_with_descendants=shared,
        uploaded_by=actor,
        supersedes=supersedes,
    )
    item.full_clean()
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError("A campanha não está em execução.")
    item.save()
    return item


@transaction.atomic
def create_action_evidence(
    *,
    actor,
    action: FindingAction,
    title: str,
    description: str = "",
    upload=None,
    url: str = "",
) -> EvidenceArtifact:
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program", "finding__owner", "owner")
        .get(pk=action.pk)
    )
    if not can_handle_finding_action(actor, action):
        raise ValidationError("O usuário não pode adicionar evidências a esta providência.")
    if action.status == FindingActionStatus.COMPLETED:
        raise ValidationError("Não é possível alterar evidências de providência concluída.")
    if upload:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
        kind = EvidenceKind.FILE
    elif url:
        original_name, size, mime_type, digest = (
            "",
            0,
            "text/uri-list",
            hashlib.sha256(url.encode()).hexdigest(),
        )
        kind = EvidenceKind.LINK
    else:
        raise ValidationError("Informe um arquivo ou link para a evidência.")
    item = EvidenceArtifact(
        program=action.finding.program,
        finding_action=action,
        kind=kind,
        title=title,
        description=description,
        url=url,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        uploaded_by=actor,
    )
    item.full_clean()
    item.save()
    return item


@transaction.atomic
def delete_evidence(*, actor, evidence: EvidenceArtifact) -> None:
    evidence = (
        EvidenceArtifact.objects.select_for_update(of=("self",))
        .select_related("finding_action__finding__program", "finding_action__finding__owner")
        .get(pk=evidence.pk)
    )
    if evidence.assessment_id:
        assessment = (
            ControlAssessment.objects.select_for_update(of=("self",))
            .select_related("campaign")
            .get(pk=evidence.assessment_id)
        )
        if assessment.executor_id != actor.pk:
            raise ValidationError("Somente o executor designado pode excluir a evidência.")
        if assessment.campaign.status != CampaignStatus.ACTIVE:
            raise ValidationError("Evidências de campanha encerrada não podem ser excluídas.")
    elif evidence.finding_action_id:
        action = FindingAction.objects.select_for_update(of=("self",)).get(pk=evidence.finding_action_id)
        if action.status == FindingActionStatus.COMPLETED:
            raise ValidationError("Evidências de providência concluída não podem ser excluídas.")
        if not can_handle_finding_action(actor, action):
            raise ValidationError("O usuário não pode excluir esta evidência.")
    else:
        raise ValidationError("Esta evidência não possui uma origem editável.")
    if evidence.successors.exists():
        raise ValidationError("A evidência possui uma sucessora e deve permanecer no histórico.")
    storage = evidence.file.storage if evidence.file else None
    stored_name = evidence.file.name if evidence.file else ""
    evidence.delete()
    if storage and stored_name:
        transaction.on_commit(lambda: storage.delete(stored_name))
