from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

MAX_SAFE_PDF_SIZE = 20 * 1024 * 1024

_ACTIVE_PDF_KEYS = {
    "/AA",
    "/AcroForm",
    "/EF",
    "/EmbeddedFiles",
    "/JS",
    "/JavaScript",
    "/Launch",
    "/OpenAction",
    "/RichMediaContent",
    "/RichMediaSettings",
    "/XFA",
}
_ACTIVE_PDF_ACTIONS = {
    "/GoToE",
    "/GoToR",
    "/ImportData",
    "/JavaScript",
    "/Launch",
    "/Movie",
    "/Rendition",
    "/Sound",
    "/SubmitForm",
}
_ACTIVE_PDF_SUBTYPES = {
    "/FileAttachment",
    "/Movie",
    "/RichMedia",
    "/Screen",
    "/Sound",
    "/Widget",
}
_ACTIVE_PDF_TYPES = {"/Filespec"}


def _resolve_pdf_value(value):
    seen: set[tuple[int, int]] = set()
    while isinstance(value, IndirectObject):
        key = (value.idnum, value.generation)
        if key in seen:
            break
        seen.add(key)
        value = value.get_object()
    return value


def pdf_has_active_content(reader: PdfReader) -> bool:
    indirect_objects: set[tuple[int, int]] = set()
    direct_objects: set[int] = set()
    stack = [reader.trailer]
    inspected = 0

    while stack:
        value = stack.pop()
        inspected += 1
        if inspected > 20_000:
            return True
        if isinstance(value, IndirectObject):
            key = (value.idnum, value.generation)
            if key in indirect_objects:
                continue
            indirect_objects.add(key)
            stack.append(value.get_object())
            continue

        if isinstance(value, DictionaryObject):
            object_id = id(value)
            if object_id in direct_objects:
                continue
            direct_objects.add(object_id)
            keys = {str(key) for key in value}
            if keys & _ACTIVE_PDF_KEYS:
                return True
            if str(_resolve_pdf_value(value.get("/S", ""))) in _ACTIVE_PDF_ACTIONS:
                return True
            if str(_resolve_pdf_value(value.get("/Subtype", ""))) in _ACTIVE_PDF_SUBTYPES:
                return True
            if str(_resolve_pdf_value(value.get("/Type", ""))) in _ACTIVE_PDF_TYPES:
                return True
            stack.extend(value.values())
            continue

        if isinstance(value, (ArrayObject, list, tuple)):
            stack.extend(value)

    return False


def inspect_safe_pdf(
    upload, *, document_label: str = gettext_lazy("document"), max_size: int = MAX_SAFE_PDF_SIZE
):
    """Validate an uploaded PDF and return its durable metadata.

    The caller remains responsible for persisting the upload. The stream is rewound
    before returning so the same upload can be assigned directly to a FileField.
    """

    name = Path(upload.name).name
    if Path(name).suffix.casefold() != ".pdf":
        raise ValidationError(
            gettext("The {value0} must be in PDF format.").format(value0=f"{document_label}")
        )
    size = getattr(upload, "size", 0)
    if size <= 0 or size > max_size:
        raise ValidationError(
            gettext("The PDF must have content and not more than {value0} MiB.").format(
                value0=f"{max_size // 1024 // 1024}"
            )
        )
    upload.seek(0)
    content = upload.read()
    upload.seek(0)
    if len(content) > max_size:
        raise ValidationError(
            gettext("The PDF exceeds the limit of {value0} MiB.").format(value0=f"{max_size // 1024 // 1024}")
        )
    if not content.startswith(b"%PDF-"):
        raise ValidationError(gettext("File signature does not match PDF."))
    from core.native import inspect_pdf_native

    native_result = inspect_pdf_native(content, strict_uri=False)
    if native_result is not None:
        digest, _pages = native_result
        return name, len(content), "application/pdf", digest
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ValidationError(gettext("Encrypted PDFs are not accepted."))
        if not len(reader.pages):
            raise ValidationError(gettext("The PDF must have at least one page."))
        has_active_content = pdf_has_active_content(reader)
    except ValidationError:
        raise
    except (OSError, PyPdfError, TypeError, ValueError, RecursionError) as exc:
        raise ValidationError(gettext("The PDF is invalid or corrupted.")) from exc
    if has_active_content:
        raise ValidationError(gettext("PDFs with active content or embedded files are not accepted."))
    return name, len(content), "application/pdf", hashlib.sha256(content).hexdigest()
