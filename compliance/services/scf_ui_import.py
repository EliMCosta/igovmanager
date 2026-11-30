"""Async, hardened UI import workflow for official SCF Excel (.xlsx) workbooks."""

from __future__ import annotations

import gzip
import hashlib
import io
import logging
import zipfile
import zlib
from pathlib import Path
from uuid import uuid4

import orjson
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext

from compliance.models import (
    CatalogImportFormat,
    CatalogImportStatus,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControlEquivalence,
    SCFReferenceEdition,
)
from compliance.permissions import can_manage_catalog_imports
from compliance.reference_data.extract_scf_edition import (
    encode,
    extract_edition_bytes,
    inspect_workbook_headers,
)
from compliance.services.scf_equivalence import compute_equivalences_for_preview
from compliance.services.scf_loader import (
    CatalogPreviewOutdated,
    install_verified_bundle,
    previous_scf_release,
)
from compliance.services.scf_xlsx_guard import MAX_XLSX_BYTES, validate_safe_xlsx
from core.models import AuditEvent, BackgroundJob, lock_task_graph

logger = logging.getLogger(__name__)


def _safe_filename(name: str) -> str:
    clean = Path(str(name or "scf.xlsx")).name
    return clean[:255] or "scf.xlsx"


def _queue_validation(batch):
    BackgroundJob.enqueue(
        "compliance.catalog.validate_xlsx",
        {"batch_id": str(batch.pk)},
        unique_key=f"scf-xlsx-validate:{batch.pk}:{uuid4().hex}",
    )


@transaction.atomic
def enqueue_xlsx_import(upload, actor) -> SCFCatalogImport:
    """Validate an uploaded .xlsx defensively and enqueue asynchronous workbook extraction."""
    if not can_manage_catalog_imports(actor):
        raise PermissionDenied
    declared_size = getattr(upload, "size", None)
    if declared_size is not None and declared_size > MAX_XLSX_BYTES:
        raise ValidationError(
            gettext("The Excel workbook exceeds the maximum allowed size ({limit} MB).").format(
                limit=MAX_XLSX_BYTES // (1024 * 1024)
            )
        )
    raw_bytes = upload.read(MAX_XLSX_BYTES + 1) if hasattr(upload, "read") else bytes(upload)
    filename = _safe_filename(getattr(upload, "name", "scf.xlsx"))
    source_hash = validate_safe_xlsx(raw_bytes, filename=filename)

    if SCFCatalogRelease.objects.filter(source_hash=source_hash).exists():
        raise ValidationError(gettext("This official SCF workbook has already been installed."))
    if SCFCatalogImport.objects.filter(source_hash=source_hash).exists():
        raise ValidationError(gettext("This official SCF workbook has already been uploaded."))

    try:
        with transaction.atomic():
            batch = SCFCatalogImport.objects.create(
                original_name=filename,
                import_format=CatalogImportFormat.XLSX,
                source_hash=source_hash,
                source_content=raw_bytes,
                uploaded_by=actor,
                status=CatalogImportStatus.UPLOADED,
            )
    except IntegrityError as exc:
        raise ValidationError(gettext("This official SCF workbook has already been uploaded.")) from exc
    _queue_validation(batch)
    AuditEvent.append(
        action="SCF_CATALOG_IMPORT_UPLOADED",
        object_type="compliance.scfcatalogimport",
        object_id=str(batch.pk),
        actor=actor,
        after={"original_name": filename, "source_hash": source_hash},
    )
    return batch


def _pack_staged_bundle(extracted: dict, eq_plan: dict) -> bytes:
    """Pack pre-encoded bundle assets into a ZIP archive without re-serializing or re-gzipping."""
    raw = extracted.get("raw") or {}
    catalog_raw = raw.get("catalog.json") or encode(extracted["catalog"])
    matrix_raw = raw.get("matrix.json") or encode(extracted["matrix"])
    controls_raw = raw.get("controls.json.gz") or gzip.compress(encode(extracted["controls"]), mtime=0)
    objectives_raw = raw.get("objectives.json.gz") or gzip.compress(encode(extracted["objectives"]), mtime=0)
    meta = {
        "version": extracted["version"],
        "source_hash": extracted["source_hash"],
        "manifest": extracted["manifest"],
        "equivalence_plan": eq_plan,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("meta.json", encode(meta), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("catalog.json", catalog_raw, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("matrix.json", matrix_raw, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("controls.json.gz", controls_raw, compress_type=zipfile.ZIP_STORED)
        zf.writestr("objectives.json.gz", objectives_raw, compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()


def _unpack_staged_bundle(staged_bytes: bytes) -> tuple[dict, dict]:
    if staged_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(staged_bytes), "r") as zf:
            meta = orjson.loads(zf.read("meta.json"))
            catalog_raw = zf.read("catalog.json")
            matrix_raw = zf.read("matrix.json")
            controls_raw = zf.read("controls.json.gz")
            objectives_raw = zf.read("objectives.json.gz")
        manifest = meta["manifest"]
        expected = manifest["files"]
        for name, raw in (
            ("catalog.json", catalog_raw),
            ("matrix.json", matrix_raw),
            ("controls.json.gz", controls_raw),
            ("objectives.json.gz", objectives_raw),
        ):
            if hashlib.sha256(raw).hexdigest() != expected.get(name):
                raise ValueError(f"Staged SCF bundle integrity mismatch: {name}")
        bundle = {
            "version": meta["version"],
            "manifest": manifest,
            "source_hash": meta["source_hash"],
            "raw": {
                "catalog.json": catalog_raw,
                "matrix.json": matrix_raw,
                "controls.json.gz": controls_raw,
                "objectives.json.gz": objectives_raw,
            },
            "catalog": orjson.loads(catalog_raw),
            "matrix": orjson.loads(matrix_raw),
            "controls": orjson.loads(gzip.decompress(controls_raw)),
            "objectives": orjson.loads(gzip.decompress(objectives_raw)),
        }
        return bundle, meta.get("equivalence_plan") or {}

    # Legacy gzip-JSON staged format fallback.
    payload = orjson.loads(gzip.decompress(staged_bytes))
    manifest = payload["manifest"]
    catalog_raw = encode(payload["catalog"])
    matrix_raw = encode(payload["matrix"])
    controls_raw = gzip.compress(encode(payload["controls"]), mtime=0)
    objectives_raw = gzip.compress(encode(payload["objectives"]), mtime=0)
    expected = manifest["files"]
    for name, raw in (
        ("catalog.json", catalog_raw),
        ("matrix.json", matrix_raw),
        ("controls.json.gz", controls_raw),
        ("objectives.json.gz", objectives_raw),
    ):
        if hashlib.sha256(raw).hexdigest() != expected.get(name):
            raise ValueError(f"Staged SCF bundle integrity mismatch: {name}")
    bundle = {
        "version": payload["version"],
        "manifest": manifest,
        "source_hash": payload["source_hash"],
        "raw": {
            "catalog.json": catalog_raw,
            "matrix.json": matrix_raw,
            "controls.json.gz": controls_raw,
            "objectives.json.gz": objectives_raw,
        },
        "catalog": payload["catalog"],
        "matrix": payload["matrix"],
        "controls": payload["controls"],
        "objectives": payload["objectives"],
    }
    return bundle, payload.get("equivalence_plan") or {}


@transaction.atomic
def run_validate_xlsx_job(batch_id: str) -> dict:
    """Worker handler: inspect workbook headers, extract edition, and compute diff + equivalences."""
    batch = SCFCatalogImport.objects.select_for_update().get(pk=batch_id)
    if batch.import_format != CatalogImportFormat.XLSX:
        return {"status": "IGNORED", "reason": "not-xlsx"}
    if batch.status not in {CatalogImportStatus.UPLOADED, CatalogImportStatus.VALIDATING}:
        return {"status": batch.status, "batch_id": str(batch.pk)}
    if not batch.source_content:
        batch.status = CatalogImportStatus.FAILED
        batch.error = gettext("Workbook source bytes are missing.")
        batch.save(update_fields=["status", "error", "updated_at"])
        return {"status": "FAILED", "batch_id": str(batch.pk)}

    batch.status = CatalogImportStatus.VALIDATING
    batch.error = ""
    batch.save(update_fields=["status", "error", "updated_at"])

    raw_bytes = bytes(batch.source_content)
    try:
        validate_safe_xlsx(raw_bytes, filename=batch.original_name)
        header_info = inspect_workbook_headers(raw_bytes, mapping_overrides=batch.mapping_overrides)
        if not header_info["ready"]:
            batch.status = CatalogImportStatus.NEEDS_MAPPING
            batch.detected_version = header_info.get("detected_version", "")
            batch.summary = {"mapping_state": header_info}
            batch.error = ""
            batch.save(update_fields=["status", "detected_version", "summary", "error", "updated_at"])
            return {"status": "NEEDS_MAPPING", "batch_id": str(batch.pk)}

        extracted = extract_edition_bytes(
            raw_bytes,
            version=header_info.get("detected_version") or None,
            mapping_overrides=batch.mapping_overrides,
        )
        version = extracted["version"]
        if SCFCatalogRelease.objects.filter(is_builtin=True, version=version).exists():
            raise ValueError(
                gettext("SCF {version} is already installed in this environment.").format(version=version)
            )
        previous_release = previous_scf_release(version)
        eq_plan = compute_equivalences_for_preview(
            previous_release,
            extracted["controls"],
            extracted["objectives"],
            equivalence_overrides=batch.equivalence_overrides,
        )
        staged = _pack_staged_bundle(extracted, eq_plan)
        batch.status = CatalogImportStatus.VALIDATED
        batch.detected_version = version
        batch.summary = {
            **extracted["controls"]["summary"],
            "assessment_objectives": extracted["manifest"]["counts"]["assessment_objectives"],
            "risks": extracted["manifest"]["counts"]["risks"],
            "threats": extracted["manifest"]["counts"]["threats"],
            "mapping_state": header_info,
        }
        batch.diff = eq_plan["diff"]
        batch.warnings = extracted["controls"].get("warnings", [])
        batch.staged_bundle = staged
        batch.error = ""
        batch.save(
            update_fields=[
                "status",
                "detected_version",
                "summary",
                "diff",
                "warnings",
                "staged_bundle",
                "error",
                "updated_at",
            ]
        )
        return {"status": "VALIDATED", "batch_id": str(batch.pk), "version": version}
    except (ValueError, ValidationError, KeyError) as exc:
        message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        batch.status = CatalogImportStatus.FAILED
        batch.error = message
        batch.save(update_fields=["status", "error", "updated_at"])
        return {"status": "FAILED", "batch_id": str(batch.pk), "error": message}
    except DatabaseError:
        raise
    except Exception as exc:
        logger.exception("Unexpected error validating SCF workbook batch %s", batch.pk)
        message = str(exc) or gettext("Unexpected error while validating the Excel workbook.")
        batch.status = CatalogImportStatus.FAILED
        batch.error = message
        batch.save(update_fields=["status", "error", "updated_at"])
        return {"status": "FAILED", "batch_id": str(batch.pk), "error": message}


@transaction.atomic
def save_import_mapping_overrides(
    batch: SCFCatalogImport,
    actor,
    *,
    sheet_overrides: dict[str, str],
    column_overrides: dict[str, str],
) -> SCFCatalogImport:
    """Persist user-supplied sheet/column header overrides and re-enqueue validation."""
    if not can_manage_catalog_imports(actor):
        raise PermissionDenied
    lock_task_graph()
    batch = SCFCatalogImport.objects.select_for_update().get(pk=batch.pk)
    if batch.import_format != CatalogImportFormat.XLSX:
        raise ValidationError(gettext("Historical CSV imports cannot be modified."))
    if batch.status not in {
        CatalogImportStatus.NEEDS_MAPPING,
        CatalogImportStatus.FAILED,
        CatalogImportStatus.VALIDATED,
    }:
        raise ValidationError(gettext("This import cannot accept mapping changes in its current state."))
    batch.mapping_overrides = {
        section: {
            **batch.mapping_overrides.get(section, {}),
            **{key: value.strip() for key, value in overrides.items() if value.strip()},
        }
        for section, overrides in (("sheets", sheet_overrides), ("columns", column_overrides))
    }
    batch.status = CatalogImportStatus.UPLOADED
    batch.error = ""
    batch.staged_bundle = None
    batch.save(update_fields=["mapping_overrides", "status", "error", "staged_bundle", "updated_at"])
    _queue_validation(batch)
    AuditEvent.append(
        action="SCF_CATALOG_IMPORT_MAPPING_UPDATED",
        object_type="compliance.scfcatalogimport",
        object_id=str(batch.pk),
        actor=actor,
        after={"mapping_overrides": batch.mapping_overrides},
    )
    return batch


@transaction.atomic
def confirm_xlsx_import(batch: SCFCatalogImport, actor) -> SCFCatalogImport:
    """Confirm a validated XLSX batch and enqueue atomic publication into PostgreSQL."""
    if not can_manage_catalog_imports(actor):
        raise PermissionDenied
    lock_task_graph()
    batch = SCFCatalogImport.objects.select_for_update().get(pk=batch.pk)
    if batch.import_format != CatalogImportFormat.XLSX:
        raise ValidationError(gettext("Historical CSV imports cannot be confirmed."))
    if batch.status != CatalogImportStatus.VALIDATED or not batch.staged_bundle:
        raise ValidationError(gettext("Only validated SCF workbook imports can be published."))
    batch.status = CatalogImportStatus.PROCESSING
    batch.confirmed_by = actor
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_by", "confirmed_at", "updated_at"])
    BackgroundJob.enqueue(
        "compliance.catalog.install_xlsx",
        {"batch_id": str(batch.pk), "confirmed_at": batch.confirmed_at.isoformat()},
        unique_key=f"scf-xlsx-install:{batch.pk}:{uuid4().hex}",
    )
    AuditEvent.append(
        action="SCF_CATALOG_IMPORT_CONFIRMED",
        object_type="compliance.scfcatalogimport",
        object_id=str(batch.pk),
        actor=actor,
        after={"detected_version": batch.detected_version, "source_hash": batch.source_hash},
    )
    return batch


@transaction.atomic
def run_install_xlsx_job(batch_id: str, *, confirmed_at: str | None = None) -> dict:
    """Worker handler: atomically publish staged SCF edition + equivalences into PostgreSQL."""
    lock_task_graph()
    batch = (
        SCFCatalogImport.objects.select_for_update(of=("self",))
        .select_related("uploaded_by", "confirmed_by")
        .get(pk=batch_id)
    )
    if batch.import_format != CatalogImportFormat.XLSX:
        return {"status": "IGNORED", "reason": "not-xlsx"}
    if batch.status == CatalogImportStatus.COMPLETED:
        reference_id = SCFReferenceEdition.objects.values_list("pk", flat=True).get(
            version=batch.detected_version
        )
        return {
            "status": batch.status,
            "batch_id": str(batch.pk),
            "release_id": str(batch.installed_release_id),
            "reference_edition_id": str(reference_id),
            "version": batch.detected_version,
            "equivalences_created": SCFControlEquivalence.objects.filter(
                target_release_id=batch.installed_release_id
            ).count(),
        }
    if batch.status != CatalogImportStatus.PROCESSING or (
        confirmed_at is not None
        and (batch.confirmed_at is None or batch.confirmed_at.isoformat() != confirmed_at)
    ):
        return {"status": "IGNORED", "reason": "stale-confirmation", "batch_id": str(batch.pk)}
    if not batch.staged_bundle:
        batch.status = CatalogImportStatus.FAILED
        batch.error = gettext("Validated SCF bundle is missing.")
        batch.save(update_fields=["status", "error", "updated_at"])
        return {"status": "FAILED", "batch_id": str(batch.pk)}
    try:
        bundle, reviewed_plan = _unpack_staged_bundle(bytes(batch.staged_bundle))
        version = bundle["version"]
        if SCFCatalogRelease.objects.filter(is_builtin=True, version=version).exists():
            raise ValidationError(
                gettext("SCF {version} is already installed in this environment.").format(version=version)
            )
        result = install_verified_bundle(
            bundle,
            actor=batch.confirmed_by or batch.uploaded_by,
            source="WEB",
            audit_action="SCF_CATALOG_EDITION_IMPORTED",
            source_name=f"SCF {version} · {batch.original_name}",
            reviewed_plan=reviewed_plan,
        )
    except CatalogPreviewOutdated:
        batch.status = CatalogImportStatus.UPLOADED
        batch.confirmed_by = None
        batch.confirmed_at = None
        batch.staged_bundle = None
        batch.error = gettext("The previous SCF edition changed. Review and confirm the updated preview.")
        batch.save(
            update_fields=["status", "confirmed_by", "confirmed_at", "staged_bundle", "error", "updated_at"]
        )
        _queue_validation(batch)
        return {"status": "REVALIDATION_QUEUED", "batch_id": str(batch.pk)}
    except (ValueError, ValidationError, KeyError, OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        batch.status = CatalogImportStatus.FAILED
        batch.error = message
        batch.save(update_fields=["status", "error", "updated_at"])
        return {"status": "FAILED", "batch_id": str(batch.pk), "error": message}

    batch.status = CatalogImportStatus.COMPLETED
    batch.completed_at = timezone.now()
    batch.installed_release_id = result["release_id"]
    batch.source_content = None
    batch.staged_bundle = None
    batch.error = ""
    batch.save(
        update_fields=[
            "status",
            "completed_at",
            "installed_release",
            "source_content",
            "staged_bundle",
            "error",
            "updated_at",
        ]
    )
    return {**result, "status": "COMPLETED", "batch_id": str(batch.pk)}
