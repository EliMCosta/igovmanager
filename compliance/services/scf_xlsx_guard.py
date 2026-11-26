"""Defensive validation of uploaded SCF Excel (.xlsx) workbooks before parsing."""

from __future__ import annotations

import hashlib
import io
import lzma
import zipfile
import zlib

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

MAX_XLSX_BYTES = 25 * 1024 * 1024  # 25 MB compressed
MAX_ZIP_ENTRIES = 250
MAX_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # 300 MB total uncompressed
MAX_COMPRESSION_RATIO = 120
STREAM_CHUNK_BYTES = 64 * 1024
FORBIDDEN_XML_TOKENS = (b"<!doctype", b"<!entity")
REQUIRED_OOXML_ENTRIES = ("[Content_Types].xml", "xl/workbook.xml")


def _check_entry_stream(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    remaining_budget: int,
    scan_xml: bool,
) -> int:
    """Decompress a single ZIP member within ``remaining_budget`` and scan XML for DTD/XXE."""
    entry_actual = 0
    tail = b""
    with archive.open(info, "r") as member:
        while True:
            to_read = min(STREAM_CHUNK_BYTES, remaining_budget - entry_actual + 1)
            chunk = member.read(to_read)
            if not chunk:
                break
            entry_actual += len(chunk)
            if entry_actual > remaining_budget:
                raise ValidationError(gettext("The workbook exceeds the uncompressed safety limit."))
            if scan_xml:
                # Strip NUL bytes so UTF-16LE/BE and UTF-32 XML declarations cannot evade detection.
                normalized = chunk.replace(b"\x00", b"").lower()
                window = tail + normalized
                if any(token in window for token in FORBIDDEN_XML_TOKENS):
                    raise ValidationError(
                        gettext("The workbook contains disallowed XML entity or DOCTYPE declarations.")
                    )
                tail = window[-32:]
    if entry_actual != info.file_size:
        raise ValidationError(gettext("The workbook archive has inconsistent entry sizes and was rejected."))
    if entry_actual > 1024 * 1024:
        if info.compress_size <= 0 or (entry_actual / info.compress_size) > MAX_COMPRESSION_RATIO:
            raise ValidationError(gettext("The workbook has an abnormal compression ratio and was rejected."))
    return entry_actual


def validate_safe_xlsx(raw_bytes: bytes, *, filename: str = "") -> str:
    """Validate OOXML ZIP/XML invariants to block zip bombs, path traversal, and XXE.

    Returns the SHA-256 hex digest of ``raw_bytes`` on success.
    """
    if filename and not filename.lower().endswith(".xlsx"):
        raise ValidationError(gettext("Upload an official SCF Excel workbook (.xlsx)."))
    if not raw_bytes:
        raise ValidationError(gettext("The uploaded file is empty."))
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ValidationError(
            gettext("The Excel workbook exceeds the maximum allowed size ({limit} MB).").format(
                limit=MAX_XLSX_BYTES // (1024 * 1024)
            )
        )
    stream = io.BytesIO(raw_bytes)
    if not zipfile.is_zipfile(stream):
        raise ValidationError(gettext("The uploaded file is not a valid .xlsx workbook."))
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValidationError(gettext("The workbook archive contains too many entries."))
            names: set[str] = set()
            declared_total = 0
            actual_total = 0
            for info in infos:
                name = info.filename
                if name.startswith("/") or "\\" in name or ".." in name.split("/"):
                    raise ValidationError(gettext("The workbook archive contains unsafe entry paths."))
                names.add(name)
                declared_total += info.file_size
                if declared_total > MAX_UNCOMPRESSED_BYTES:
                    raise ValidationError(gettext("The workbook exceeds the uncompressed safety limit."))
                if info.file_size > 1024 * 1024:
                    if (
                        info.compress_size <= 0
                        or (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO
                    ):
                        raise ValidationError(
                            gettext("The workbook has an abnormal compression ratio and was rejected.")
                        )
                if info.is_dir():
                    continue
                remaining_budget = MAX_UNCOMPRESSED_BYTES - actual_total
                lower = name.lower()
                actual_total += _check_entry_stream(
                    archive,
                    info,
                    remaining_budget=remaining_budget,
                    scan_xml=lower.endswith((".xml", ".rels")),
                )
            missing = [entry for entry in REQUIRED_OOXML_ENTRIES if entry not in names]
            if missing:
                raise ValidationError(
                    gettext("The uploaded file is missing required Excel workbook structure.")
                )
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
        raise ValidationError(gettext("The uploaded file is not a valid .xlsx workbook.")) from exc
    return hashlib.sha256(raw_bytes).hexdigest()
