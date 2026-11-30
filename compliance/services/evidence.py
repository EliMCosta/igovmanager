from __future__ import annotations

import hashlib
import lzma
import mimetypes
import re
import stat
import zipfile
import zlib
from io import BytesIO
from pathlib import Path, PurePosixPath

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone
from django.utils.translation import gettext
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from compliance.lifecycle import program_write, writable_programs
from compliance.models import (
    CLOSED_ACTION_STATUSES,
    AssessmentState,
    CampaignStatus,
    ControlAssessment,
    EvidenceArtifact,
    EvidenceKind,
    FindingAction,
)
from compliance.permissions import (
    can_execute_assessment,
    can_handle_finding_action,
    hidden_campaigns,
)
from core.holders import holds
from core.xml_safe import XMLParseError, safe_xml_fromstring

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
    "/AcroForm",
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
    "/RichMediaContent",
    "/RichMediaSettings",
    "/SubmitForm",
    "/URI",
    "/XFA",
}
FORBIDDEN_PDF_ACTIONS = {
    "/GoToE",
    "/GoToR",
    "/ImportData",
    "/JavaScript",
    "/Launch",
    "/Movie",
    "/Rendition",
    "/Sound",
    "/SubmitForm",
    "/URI",
}
FORBIDDEN_PDF_SUBTYPES = {
    "/FileAttachment",
    "/Movie",
    "/RichMedia",
    "/Screen",
    "/Sound",
    "/Widget",
}
FORBIDDEN_PDF_TYPES = {"/Filespec"}
MAX_OFFICE_MEMBERS = 2_000
MAX_OFFICE_UNCOMPRESSED = 50 * 1024 * 1024


def _resolve_pdf_value(value):
    seen: set[tuple[int, int]] = set()
    while isinstance(value, IndirectObject):
        identity = (value.idnum, value.generation)
        if identity in seen:
            break
        seen.add(identity)
        value = value.get_object()
    return value


def _validate_passive_pdf(content: bytes) -> None:
    from core.native import inspect_pdf_native

    if inspect_pdf_native(content, strict_uri=True) is not None:
        return
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ValidationError(gettext("Password protected PDFs are not accepted."))
        stack = [reader.trailer]
        seen_indirect = set()
        seen_direct: set[int] = set()
        inspected = 0
        while stack:
            value = stack.pop()
            inspected += 1
            if inspected > 20_000:
                raise ValidationError(gettext("The PDF has an excessively complex structure."))
            if isinstance(value, IndirectObject):
                identity = (value.idnum, value.generation)
                if identity in seen_indirect:
                    continue
                seen_indirect.add(identity)
                stack.append(value.get_object())
            elif isinstance(value, DictionaryObject):
                direct_id = id(value)
                if direct_id in seen_direct:
                    continue
                seen_direct.add(direct_id)
                for key, child in value.items():
                    if str(key) in FORBIDDEN_PDF_KEYS:
                        raise ValidationError(
                            gettext("PDFs with actions, external links or embedded content are not accepted.")
                        )
                    stack.append(child)
                action_type = str(_resolve_pdf_value(value.get("/S", "")))
                subtype = str(_resolve_pdf_value(value.get("/Subtype", "")))
                obj_type = str(_resolve_pdf_value(value.get("/Type", "")))
                if (
                    action_type in FORBIDDEN_PDF_ACTIONS
                    or subtype in FORBIDDEN_PDF_SUBTYPES
                    or obj_type in FORBIDDEN_PDF_TYPES
                ):
                    raise ValidationError(
                        gettext("PDFs with actions, external links or embedded content are not accepted.")
                    )
            elif isinstance(value, (ArrayObject, list, tuple)):
                stack.extend(value)
        list(reader.pages)
    except ValidationError:
        raise
    except (PdfReadError, ValueError, TypeError, OSError) as exc:
        raise ValidationError(gettext("The internal PDF structure is invalid.")) from exc


def _validate_office_member(info: zipfile.ZipInfo) -> str:
    name = info.filename
    path = PurePosixPath(name)
    if not name or "\\" in name or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValidationError(gettext("The Office document contains invalid internal paths."))
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
        raise ValidationError(gettext("The Office document contains an unsafe internal file type."))
    if info.flag_bits & 0x1:
        raise ValidationError(gettext("Office documents with encrypted internal content are not accepted."))
    if info.file_size > 1024 * 1024 and info.file_size > max(1, info.compress_size) * 100:
        raise ValidationError(gettext("The Office document has an unsafe compression rate."))
    return name.casefold()


def _read_office_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    remaining_budget: int,
    collect: bool,
) -> tuple[int, bytes]:
    actual = 0
    chunks: list[bytes] = []
    with archive.open(info, "r") as member:
        while True:
            to_read = min(64 * 1024, remaining_budget - actual + 1)
            chunk = member.read(to_read)
            if not chunk:
                break
            actual += len(chunk)
            if actual > remaining_budget:
                raise ValidationError(gettext("The uncompressed Office document exceeds the safe limit."))
            if collect:
                chunks.append(chunk)
    if actual != info.file_size:
        raise ValidationError(gettext("The Office document signature is invalid."))
    if actual > 1024 * 1024 and actual > max(1, info.compress_size) * 100:
        raise ValidationError(gettext("The Office document has an unsafe compression rate."))
    return actual, b"".join(chunks) if collect else b""


XLSX_FORMULA_TAGS = {"f", "definedname", "formula", "formula1", "formula2"}
XLSX_FORMULA_LITERAL = re.compile(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'')


def _is_xlsx_dde(elem) -> bool:
    """DDE links, or formulas using Excel's app|topic!item DDE syntax outside quoted literals."""
    local = elem.tag.rsplit("}", 1)[-1].casefold()
    if local == "ddelink":
        return True
    return local in XLSX_FORMULA_TAGS and "|" in XLSX_FORMULA_LITERAL.sub("", elem.text or "")


def _validate_passive_office(content: bytes, extension: str) -> None:
    from core.native import inspect_office_native

    mode = "evidence_xlsx" if extension == ".xlsx" else "evidence_docx"
    if inspect_office_native(content, mode=mode) is not None:
        return
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_OFFICE_MEMBERS:
                raise ValidationError(gettext("The Office document contains too many internal files."))
            if sum(info.file_size for info in infos) > MAX_OFFICE_UNCOMPRESSED:
                raise ValidationError(gettext("The uncompressed Office document exceeds the safe limit."))
            names = [_validate_office_member(info) for info in infos]
            if len(names) != len(set(names)):
                raise ValidationError(gettext("The Office document contains duplicated internal paths."))
            active_name = any(
                name.endswith((".exe", ".dll", ".com", ".bat", ".cmd", ".js", ".vbs"))
                or "vbaproject.bin" in name
                or "/embeddings/" in name
                or "/activex/" in name
                or "/externallinks/" in name
                or "/customui/" in name
                or "/macrosheets/" in name
                or "/dialogsheets/" in name
                or name.startswith(("xl/macrosheets/", "xl/dialogsheets/"))
                or name.endswith(".bin")
                for name in names
            )
            if active_name:
                raise ValidationError(gettext("The document contains active, embedded or macro content."))
            required = "xl/workbook.xml" if extension == ".xlsx" else "word/document.xml"
            if required not in names or "[content_types].xml" not in names:
                raise ValidationError(
                    gettext("The internal structure of the document does not match the format.")
                )
            actual_total = 0
            for info, name in zip(infos, names, strict=True):
                if info.is_dir():
                    continue
                is_xml = name.endswith(".xml") or name.endswith(".rels")
                member_size, xml = _read_office_member(
                    archive,
                    info,
                    remaining_budget=MAX_OFFICE_UNCOMPRESSED - actual_total,
                    collect=is_xml,
                )
                actual_total += member_size
                if not is_xml:
                    continue
                normalized = xml.replace(b"\x00", b"").lower()
                if b"<!doctype" in normalized or b"<!entity" in normalized:
                    raise ValidationError(gettext("The Office document contains unsafe XML statements."))
                try:
                    root = safe_xml_fromstring(xml)
                except XMLParseError as exc:
                    raise ValidationError(gettext("The Office document contains invalid XML.")) from exc
                if extension == ".xlsx" and any(_is_xlsx_dde(elem) for elem in root.iter("*")):
                    raise ValidationError(gettext("The document contains active, embedded or macro content."))
                if extension == ".docx" and name.endswith(".xml"):
                    instr_texts: list[str] = []
                    for elem in root.iter("*"):
                        local = elem.tag.rsplit("}", 1)[-1].casefold()
                        if local == "instrtext" and elem.text:
                            instr_texts.append(elem.text)
                        elif local == "fldsimple":
                            for attr_key, attr_val in elem.attrib.items():
                                if (
                                    attr_key.rsplit("}", 1)[-1].casefold() == "instr"
                                    and attr_val
                                    and re.search(r"\bdde(?:auto)?\b", attr_val, re.IGNORECASE)
                                ):
                                    raise ValidationError(
                                        gettext("The document contains active, embedded or macro content.")
                                    )
                    if instr_texts and (
                        re.search(r"\bdde(?:auto)?\b", "".join(instr_texts), re.IGNORECASE)
                        or re.search(r"\bdde(?:auto)?\b", " ".join(instr_texts), re.IGNORECASE)
                    ):
                        raise ValidationError(
                            gettext("The document contains active, embedded or macro content.")
                        )
                if name == "[content_types].xml":
                    if b"macroenabled" in normalized or b"vba" in normalized:
                        raise ValidationError(gettext("The Office document declares macro content."))
                if name.endswith(".rels"):
                    for relationship in root.iter("*"):
                        attributes = {key.casefold(): value for key, value in relationship.attrib.items()}
                        if attributes.get("targetmode", "").casefold() == "external":
                            raise ValidationError(
                                gettext("Office documents with external relationships are not accepted.")
                            )
                        relation_type = attributes.get("type", "").casefold()
                        if any(
                            marker in relation_type for marker in ("oleobject", "package", "attachedtemplate")
                        ):
                            raise ValidationError(
                                gettext("The Office document contains an active relationship.")
                            )
    except ValidationError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        lzma.LZMAError,
        EOFError,
        RuntimeError,
        NotImplementedError,
        OSError,
    ) as exc:
        raise ValidationError(gettext("The Office document signature is invalid.")) from exc


def inspect_evidence_file(upload) -> tuple[str, int, str, str]:
    name = Path(upload.name).name
    extension = Path(name).suffix.casefold()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValidationError(gettext("Format not allowed. Use PDF, PNG, JPEG, TXT, CSV, XLSX or DOCX."))
    size = getattr(upload, "size", None)
    if size is None:
        upload.seek(0, 2)
        size = upload.tell()
    if size <= 0:
        raise ValidationError(gettext("The evidence file is empty."))
    if size > MAX_EVIDENCE_SIZE:
        raise ValidationError(gettext("The evidence file exceeds the limit of 20 MiB."))
    upload.seek(0)
    content = upload.read()
    upload.seek(0)
    size = len(content)
    if size > MAX_EVIDENCE_SIZE:
        raise ValidationError(gettext("The evidence file exceeds the limit of 20 MiB."))
    if content.startswith((b"MZ", b"\x7fELF")):
        raise ValidationError(gettext("Executable files are not accepted as evidence."))
    if extension == ".pdf" and not content.startswith(b"%PDF-"):
        raise ValidationError(gettext("File signature does not match PDF."))
    if extension == ".pdf":
        _validate_passive_pdf(content)
    if extension == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValidationError(gettext("File signature does not match PNG."))
    if extension in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise ValidationError(gettext("File signature does not match JPEG."))
    if extension in {".txt", ".csv"}:
        if b"\x00" in content:
            raise ValidationError(gettext("The text file contains binary data."))
        try:
            content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValidationError(gettext("TXT and CSV files should use UTF-8 encoding.")) from exc
        if content.lstrip().startswith(b"#!"):
            raise ValidationError(gettext("Executable scripts are not accepted as text evidence."))
    if extension in {".xlsx", ".docx"}:
        _validate_passive_office(content, extension)
    mime = MIME_BY_EXTENSION.get(extension) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return name, size, mime, hashlib.sha256(content).hexdigest()


@program_write("program")
@transaction.atomic
def create_evidence(
    *,
    actor,
    program,
    assessment,
    title,
    description="",
    upload=None,
    erl_code="",
    shared=False,
    test_execution=None,
    supersedes=None,
    valid_until=None,
    record_url="",
):
    """People always attach a file; record_url is only for system-collected internal records."""
    if not holds(actor, assessment, "executor"):
        raise ValidationError(gettext("Only the assigned assessor can add evidence."))
    if upload:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
        kind = EvidenceKind.FILE
    elif record_url:
        original_name, size, mime_type = "", 0, "text/uri-list"
        digest = hashlib.sha256(record_url.encode()).hexdigest()
        kind = EvidenceKind.LINK
    else:
        raise ValidationError(gettext("Attach the evidence file."))
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "program_control__control")
        .get(pk=assessment.pk)
    )
    if not holds(actor, assessment, "executor"):
        raise ValidationError(gettext("Only the assigned assessor can add evidence."))
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if not can_execute_assessment(actor, assessment):
        raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    if assessment.campaign.program_id != program.pk:
        raise ValidationError(gettext("The assessment must belong to the selected program."))
    if supersedes is not None:
        hidden = hidden_campaigns(actor)
        sup_assessment = supersedes.assessment
        sup_action = supersedes.finding_action
        if (sup_assessment is not None and hidden.filter(pk=sup_assessment.campaign_id).exists()) or (
            sup_action is not None
            and sup_action.finding.assessment_id is not None
            and hidden.filter(pk=sup_action.finding.assessment.campaign_id).exists()
        ):
            raise ValidationError(gettext("The replaced evidence is outside your scope."))
    item = EvidenceArtifact(
        program=program,
        assessment=assessment,
        test_execution=test_execution,
        kind=kind,
        title=title,
        description=description,
        url=record_url,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        erl_code=erl_code,
        shared_with_descendants=shared,
        uploaded_by=actor,
        supersedes=supersedes,
        valid_until=valid_until,
    )
    item.full_clean()
    item.save()
    return item


def reusable_evidence(assessment, *, user=None, limit: int = 20):
    """Program evidence the executor may attach again: current, reviewed originals, newest first.

    Only evidence of approved assessments is offered (never another executor's work in progress),
    never a superseded version, and never a reused copy (its original is offered instead).
    Evidence of the same SCF control comes first (carry forward), then the rest of the program's
    library (e.g. a policy that supports several controls).
    """
    today = timezone.localdate()
    already = assessment.evidence.values_list("sha256", flat=True)
    queryset = EvidenceArtifact.objects.filter(
        program_id=assessment.campaign.program_id,
        assessment__state=AssessmentState.APPROVED,
        reused_from__isnull=True,
    )
    if user is not None:
        queryset = queryset.exclude(assessment__campaign__in=hidden_campaigns(user))
    return (
        queryset
        # Only an approved replacement retires the original; a draft one must not hide it.
        .exclude(successors__assessment__state=AssessmentState.APPROVED)
        .exclude(assessment=assessment)
        .exclude(sha256__in=already)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gte=today))
        .select_related("assessment__program_control__control", "uploaded_by")
        .annotate(
            same_control=Case(
                When(
                    assessment__program_control__control__code=assessment.program_control.control.code,
                    then=Value(0),
                ),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("same_control", "-created_at")[:limit]
    )


@program_write("assessment")
@transaction.atomic
def reuse_evidence(*, actor, assessment, source: EvidenceArtifact) -> EvidenceArtifact:
    """Attach existing program evidence to ``assessment`` without uploading it again."""
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "program_control__control")
        .get(pk=assessment.pk)
    )
    if not holds(actor, assessment, "executor"):
        raise ValidationError(gettext("Only the assigned assessor can add evidence."))
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if not can_execute_assessment(actor, assessment):
        raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    selected = EvidenceArtifact.objects.select_related("assessment", "reused_from__assessment").get(
        pk=source.pk
    )
    source = selected.reused_from or selected
    if (
        source.program_id != assessment.campaign.program_id
        or source.assessment_id is None
        or source.assessment.state != AssessmentState.APPROVED
    ):
        raise ValidationError(gettext("Only evidence of this program's approved assessments can be reused."))
    hidden = hidden_campaigns(actor)
    if (
        selected.assessment_id is not None and hidden.filter(pk=selected.assessment.campaign_id).exists()
    ) or hidden.filter(pk=source.assessment.campaign_id).exists():
        raise ValidationError(gettext("The selected evidence is outside your scope."))
    if source.expired:
        raise ValidationError(gettext("Expired evidence cannot be reused; attach a current version."))
    if source.successors.filter(assessment__state=AssessmentState.APPROVED).exists():
        raise ValidationError(gettext("A newer version of this evidence exists; reuse that one instead."))
    if assessment.evidence.filter(sha256=source.sha256).exists():
        raise ValidationError(gettext("This assessment already has this evidence."))
    erl_code = (
        source.erl_code
        if source.erl_code
        and assessment.program_control.control.evidence_requests.filter(code=source.erl_code).exists()
        else ""
    )
    item = EvidenceArtifact(
        program=assessment.campaign.program,
        assessment=assessment,
        kind=source.kind,
        title=source.title,
        description=source.description,
        url=source.url,
        original_name=source.original_name,
        mime_type=source.mime_type,
        size=source.size,
        sha256=source.sha256,
        erl_code=erl_code,
        shared_with_descendants=source.shared_with_descendants,
        uploaded_by=actor,
        valid_until=source.valid_until,
        reused_from=source,
    )
    # The same stored file serves both records; deletion keeps it while another record uses it.
    item.file.name = source.file.name if source.file else ""
    item.full_clean()
    item.save()
    return item


def create_action_evidence(
    *,
    actor,
    action: FindingAction,
    title: str,
    description: str = "",
    upload=None,
) -> EvidenceArtifact:
    if not can_handle_finding_action(actor, action, permission_action="create"):
        raise ValidationError(gettext("The user cannot add evidence to this action."))
    if action.status in CLOSED_ACTION_STATUSES:
        raise ValidationError(gettext("It is not possible to alter evidence of completed action."))
    if not upload:
        raise ValidationError(gettext("Attach the evidence file."))
    # Scan up to 20 MiB PDF/Office files before taking the program/task-graph/audit locks.
    original_name, size, mime_type, digest = inspect_evidence_file(upload)
    with writable_programs(action):
        action = (
            FindingAction.objects.select_for_update(of=("self",))
            .select_related("finding__program", "finding__owner", "owner")
            .get(pk=action.pk)
        )
        if not can_handle_finding_action(actor, action, permission_action="create"):
            raise ValidationError(gettext("The user cannot add evidence to this action."))
        if action.status in CLOSED_ACTION_STATUSES:
            raise ValidationError(gettext("It is not possible to alter evidence of completed action."))
        item = EvidenceArtifact(
            program=action.finding.program,
            finding_action=action,
            kind=EvidenceKind.FILE,
            title=title,
            description=description,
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


@program_write("evidence")
@transaction.atomic
def delete_evidence(*, actor, evidence: EvidenceArtifact) -> None:
    if evidence.finding_action_id:
        from work.project_services import lock_graph

        # Finding actions sync tasks and reuse the graph lock held by program_write.
        # That lifecycle guard also precedes assessment and campaign row locks.
        lock_graph()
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
        if not holds(actor, assessment, "executor"):
            raise ValidationError(gettext("Only the assigned assessor can delete the evidence."))
        if assessment.campaign.status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("End of campaign evidence cannot be deleted."))
        if not can_execute_assessment(actor, assessment):
            raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    elif evidence.finding_action_id:
        action = FindingAction.objects.select_for_update(of=("self",)).get(pk=evidence.finding_action_id)
        if action.status in CLOSED_ACTION_STATUSES:
            raise ValidationError(gettext("Evidence of completed action cannot be deleted."))
        if not can_handle_finding_action(actor, action, permission_action="delete"):
            raise ValidationError(gettext("The user cannot delete this evidence."))
    else:
        raise ValidationError(gettext("This evidence does not have an editable origin."))
    if evidence.successors.exists():
        raise ValidationError(gettext("The evidence has a successor and must remain in history."))
    if evidence.reuses.exists():
        raise ValidationError(gettext("Other assessments reuse this evidence; it must remain in history."))
    storage = evidence.file.storage if evidence.file else None
    stored_name = evidence.file.name if evidence.file else ""
    evidence.delete()
    # A reused record shares its source's file: only remove the file when nothing else points at it.
    if storage and stored_name and not EvidenceArtifact.objects.filter(file=stored_name).exists():
        transaction.on_commit(lambda: storage.delete(stored_name))
