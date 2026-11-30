"""Optional Rust PyO3 extension (`igov_native`) bridge with automatic pure-Python fallback."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

try:
    import igov_native as _native  # type: ignore[import-not-found]
except ImportError:
    _native = None

NATIVE_AVAILABLE: bool = _native is not None


def inspect_pdf_native(content: bytes, *, strict_uri: bool = False) -> tuple[str, int] | None:
    """Scan PDF bytes in GIL-free Rust when `igov_native` is installed; return None to fall back."""
    if _native is None:
        return None
    try:
        return _native.inspect_pdf_bytes(content, strict_uri, 20_000)
    except ValueError as exc:
        code = str(exc)
        if code == "INVALID_SIGNATURE":
            raise ValidationError(gettext("File signature does not match PDF.")) from exc
        if code == "ENCRYPTED":
            raise ValidationError(
                gettext("Password protected PDFs are not accepted.")
                if strict_uri
                else gettext("Encrypted PDFs are not accepted.")
            ) from exc
        if code == "EMPTY_PAGES":
            raise ValidationError(gettext("The PDF must have at least one page.")) from exc
        if code == "TOO_COMPLEX":
            raise ValidationError(
                gettext("The PDF has an excessively complex structure.")
                if strict_uri
                else gettext("PDFs with active content or embedded files are not accepted.")
            ) from exc
        if code == "ACTIVE_CONTENT":
            raise ValidationError(
                gettext("PDFs with actions, external links or embedded content are not accepted.")
                if strict_uri
                else gettext("PDFs with active content or embedded files are not accepted.")
            ) from exc
        raise ValidationError(
            gettext("The internal PDF structure is invalid.")
            if strict_uri
            else gettext("The PDF is invalid or corrupted.")
        ) from exc


def inspect_office_native(content: bytes, *, mode: str) -> str | None:
    """Scan OOXML ZIP bytes in GIL-free Rust when `igov_native` is installed; return None to fall back."""
    if _native is None:
        return None
    is_scf = mode == "scf_xlsx"
    try:
        return _native.inspect_office_zip(content, mode)
    except ValueError as exc:
        code = str(exc)
        if is_scf:
            mapping = {
                "TOO_MANY_MEMBERS": gettext("The workbook archive contains too many entries."),
                "INVALID_PATH": gettext("The workbook archive contains unsafe entry paths."),
                "UNCOMPRESSED_LIMIT": gettext("The workbook exceeds the uncompressed safety limit."),
                "COMPRESSION_RATIO": gettext(
                    "The workbook has an abnormal compression ratio and was rejected."
                ),
                "UNSAFE_XML": gettext("The workbook contains disallowed XML entity or DOCTYPE declarations."),
                "WORKSHEET_BOUNDS": gettext("The workbook worksheet dimensions exceed the safety limits."),
                "INCONSISTENT_SIZE": gettext(
                    "The workbook archive has inconsistent entry sizes and was rejected."
                ),
                "MISSING_REQUIRED": gettext(
                    "The uploaded file is missing required Excel workbook structure."
                ),
            }
            raise ValidationError(
                mapping.get(code, gettext("The uploaded file is not a valid .xlsx workbook."))
            ) from exc
        mapping = {
            "TOO_MANY_MEMBERS": gettext("The Office document contains too many internal files."),
            "UNCOMPRESSED_LIMIT": gettext("The uncompressed Office document exceeds the safe limit."),
            "INVALID_PATH": gettext("The Office document contains invalid internal paths."),
            "UNSAFE_FILE_TYPE": gettext("The Office document contains an unsafe internal file type."),
            "ENCRYPTED_MEMBER": gettext("Office documents with encrypted internal content are not accepted."),
            "COMPRESSION_RATIO": gettext("The Office document has an unsafe compression rate."),
            "DUPLICATE_PATHS": gettext("The Office document contains duplicated internal paths."),
            "ACTIVE_OFFICE": gettext("The document contains active, embedded or macro content."),
            "MISSING_REQUIRED": gettext("The internal structure of the document does not match the format."),
            "UNSAFE_XML": gettext("The Office document contains unsafe XML statements."),
            "INVALID_XML": gettext("The Office document contains invalid XML."),
            "MACRO_CONTENT_TYPE": gettext("The Office document declares macro content."),
            "EXTERNAL_REL": gettext("Office documents with external relationships are not accepted."),
            "ACTIVE_REL": gettext("The Office document contains an active relationship."),
        }
        raise ValidationError(
            mapping.get(code, gettext("The Office document signature is invalid."))
        ) from exc


def parse_acquisition_csv_chunk_native(
    data: bytes, *, delimiter: str = ";", start_row: int = 0, max_rows: int = 1000
):
    """Parse a UTF-8 CSV chunk in GIL-free Rust when `igov_native` is installed; else return None."""
    if _native is None or len(delimiter.encode("utf-8")) != 1:
        return None
    return _native.parse_acquisition_csv_chunk(data, delimiter.encode("utf-8")[0], start_row, max_rows)


def classification_path_hash_native(parts: list[str]) -> str | None:
    if _native is None:
        return None
    return _native.classification_path_hash(parts)
