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


def pdf_has_active_content(reader: PdfReader) -> bool:
    indirect_objects: set[tuple[int, int]] = set()
    direct_objects: set[int] = set()

    def walk(value) -> bool:
        if isinstance(value, IndirectObject):
            key = (value.idnum, value.generation)
            if key in indirect_objects:
                return False
            indirect_objects.add(key)
            value = value.get_object()

        if isinstance(value, DictionaryObject):
            object_id = id(value)
            if object_id in direct_objects:
                return False
            direct_objects.add(object_id)
            keys = {str(key) for key in value}
            if keys & _ACTIVE_PDF_KEYS:
                return True
            if str(value.get("/S", "")) in _ACTIVE_PDF_ACTIONS:
                return True
            if str(value.get("/Subtype", "")) in _ACTIVE_PDF_SUBTYPES:
                return True
            if str(value.get("/Type", "")) in _ACTIVE_PDF_TYPES:
                return True
            return any(walk(item) for item in value.values())

        if isinstance(value, ArrayObject):
            return any(walk(item) for item in value)
        return False

    return walk(reader.trailer)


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
