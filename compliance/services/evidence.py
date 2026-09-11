from __future__ import annotations

import hashlib
import mimetypes
import stat
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from django.core.exceptions import ValidationError
from django.db import transaction
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from compliance.models import (
    CampaignStatus,
    ControlAssessment,
    EvidenceArtifact,
    EvidenceKind,
    FindingAction,
    FindingActionStatus,
)
from compliance.permissions import can_execute_assessment, can_handle_finding_action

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
FORBIDDEN_PDF_KEYS = {
    "/AA",
    "/EF",
    "/EmbeddedFile",
    "/EmbeddedFiles",
    "/GoToR",
    "/ImportData",
    "/JavaScript",
    "/JS",
    "/Launch",
    "/OpenAction",
    "/RichMedia",
    "/SubmitForm",
    "/URI",
}
MAX_OFFICE_MEMBERS = 2_000
MAX_OFFICE_UNCOMPRESSED = 50 * 1024 * 1024


def _validate_passive_pdf(content: bytes) -> None:
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ValidationError("PDFs protegidos por senha não são aceitos.")
        stack = [reader.trailer]
        seen_indirect = set()
        inspected = 0
        while stack:
            value = stack.pop()
            inspected += 1
            if inspected > 20_000:
                raise ValidationError("O PDF possui uma estrutura excessivamente complexa.")
            if isinstance(value, IndirectObject):
                identity = (value.idnum, value.generation)
                if identity in seen_indirect:
                    continue
                seen_indirect.add(identity)
                stack.append(value.get_object())
            elif isinstance(value, DictionaryObject):
                for key, child in value.items():
                    if str(key) in FORBIDDEN_PDF_KEYS:
                        raise ValidationError(
                            "PDFs com ações, links externos ou conteúdo incorporado não são aceitos."
                        )
                    stack.append(child)
            elif isinstance(value, (ArrayObject, list, tuple)):
                stack.extend(value)
        list(reader.pages)
    except ValidationError:
        raise
    except (PdfReadError, ValueError, TypeError, OSError) as exc:
        raise ValidationError("A estrutura interna do PDF é inválida.") from exc


def _validate_office_member(info: zipfile.ZipInfo) -> str:
    name = info.filename
    path = PurePosixPath(name)
    if not name or "\\" in name or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValidationError("O documento Office contém caminhos internos inválidos.")
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
        raise ValidationError("O documento Office contém um tipo de arquivo interno inseguro.")
    if info.flag_bits & 0x1:
        raise ValidationError("Documentos Office com conteúdo interno criptografado não são aceitos.")
    if info.file_size > 1024 * 1024 and info.file_size > max(1, info.compress_size) * 100:
        raise ValidationError("O documento Office possui uma taxa de compressão insegura.")
    return name.casefold()


def _validate_passive_office(content: bytes, extension: str) -> None:
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_OFFICE_MEMBERS:
                raise ValidationError("O documento Office contém arquivos internos demais.")
            if sum(info.file_size for info in infos) > MAX_OFFICE_UNCOMPRESSED:
                raise ValidationError("O documento Office descompactado excede o limite seguro.")
            names = [_validate_office_member(info) for info in infos]
            if len(names) != len(set(names)):
                raise ValidationError("O documento Office contém caminhos internos duplicados.")
            active_name = any(
                name.endswith((".exe", ".dll", ".com", ".bat", ".cmd", ".js", ".vbs"))
                or "vbaproject.bin" in name
                or "/embeddings/" in name
                or "/activex/" in name
                or "/externallinks/" in name
                or "/customui/" in name
                or name.endswith(".bin")
                for name in names
            )
            if active_name:
                raise ValidationError("O documento contém conteúdo ativo, incorporado ou macro.")
            required = "xl/workbook.xml" if extension == ".xlsx" else "word/document.xml"
            if required not in names or "[content_types].xml" not in names:
                raise ValidationError("A estrutura interna do documento não corresponde ao formato.")
            for info, name in zip(infos, names, strict=True):
                if not (name.endswith(".xml") or name.endswith(".rels")):
                    continue
                xml = archive.read(info)
                if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
                    raise ValidationError("O documento Office contém declarações XML inseguras.")
                try:
                    root = ElementTree.fromstring(xml)
                except ElementTree.ParseError as exc:
                    raise ValidationError("O documento Office contém XML inválido.") from exc
                if name == "[content_types].xml":
                    serialized = xml.lower()
                    if b"macroenabled" in serialized or b"vba" in serialized:
                        raise ValidationError("O documento Office declara conteúdo de macro.")
                if name.endswith(".rels"):
                    for relationship in root.iter():
                        attributes = {key.casefold(): value for key, value in relationship.attrib.items()}
                        if attributes.get("targetmode", "").casefold() == "external":
                            raise ValidationError(
                                "Documentos Office com relacionamentos externos não são aceitos."
                            )
                        relation_type = attributes.get("type", "").casefold()
                        if any(
                            marker in relation_type for marker in ("oleobject", "package", "attachedtemplate")
                        ):
                            raise ValidationError("O documento Office contém um relacionamento ativo.")
    except ValidationError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValidationError("A assinatura do documento Office é inválida.") from exc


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
    if extension == ".pdf":
        _validate_passive_pdf(content)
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
        _validate_passive_office(content, extension)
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
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.executor_id != actor.pk:
        raise ValidationError("Somente o executor designado pode adicionar evidências.")
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError("A campanha não está em execução.")
    if not can_execute_assessment(actor, assessment):
        raise ValidationError("O executor não possui permissão para executar a avaliação neste escopo.")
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
    if not can_handle_finding_action(actor, action, permission_action="create"):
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
            ControlAssessment.objects.select_for_update(of=("self", "campaign"))
            .select_related("campaign")
            .get(pk=evidence.assessment_id)
        )
        if assessment.executor_id != actor.pk:
            raise ValidationError("Somente o executor designado pode excluir a evidência.")
        if assessment.campaign.status != CampaignStatus.ACTIVE:
            raise ValidationError("Evidências de campanha encerrada não podem ser excluídas.")
        if not can_execute_assessment(actor, assessment):
            raise ValidationError("O executor não possui permissão para executar a avaliação neste escopo.")
    elif evidence.finding_action_id:
        action = FindingAction.objects.select_for_update(of=("self",)).get(pk=evidence.finding_action_id)
        if action.status == FindingActionStatus.COMPLETED:
            raise ValidationError("Evidências de providência concluída não podem ser excluídas.")
        if not can_handle_finding_action(actor, action, permission_action="delete"):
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
