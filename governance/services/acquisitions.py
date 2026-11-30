"""Source-neutral catalog import, publication and scoped acquisition commands."""

import calendar
import codecs
import csv
import hashlib
import io
import json
import unicodedata
from copy import copy, deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from tempfile import TemporaryFile

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.core.validators import DecimalValidator
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop

from core.localization import freeze_text, percent_lazy
from core.models import BackgroundJob, CapabilityCode
from core.module_access import current_availability
from core.permissions import has_action_capability, scope_queryset
from core.review import record_transition
from core.unit_scope import active_unit_scope
from governance.acquisition_models import (
    BOUND_FIELDS,
    QUALIFICATION_FIELDS,
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionImportProfile,
    AcquisitionItem,
    AcquisitionItemSource,
    AcquisitionOperation,
    LimitState,
)
from governance.expense_nature import normalize_expense_nature
from governance.models import (
    Contract,
    ICTPlanRevision,
    PlanningAction,
    PlanningNeed,
    PlanningProcurement,
    ProcurementLot,
    action_lineage,
)
from governance.services import planning_value
from governance.services.planning_access import (
    _has_cycle_capability,
    can_view_cycle,
    ensure_cycle_manager,
    ensure_need_campaign_collecting,
    ensure_need_contributor,
    scoped_planning_cycles,
)
from work.project_services import lock_graph

CAPABILITY = "management.acquisition-catalogs.read"
BATCH_SIZE = 1000
# Stored untranslated; the version page translates it for its reader.
NO_DATA_ROWS = gettext_noop("The file has no data rows.")
REASON_EXACT = gettext_noop("Exact code and description.")
REASON_INACTIVE = gettext_noop("Exact match is inactive in this version.")
REASON_NO_MATCH = gettext_noop("No exact code and description match.")


def _sanitize_filename(name):
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in base if ord(ch) >= 32 and ord(ch) != 127).strip()
    return (cleaned or "catalog.csv")[:255]


def normalize(value):
    return unicodedata.normalize("NFC", value).strip()


def builtin_profiles():
    base = {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": [],
        "levels": [],
        "selectable_default": True,
    }
    generic = {
        **base,
        "code": "code",
        "description": "description",
        "nature": "nature",
        "status": "active",
        "status_values": {"true": True, "false": False},
        "levels": [
            {"label": f"Level {n}", "code": f"level_{n}_code", "name": f"level_{n}_name"}
            for n in range(1, 11)
        ],
    }
    group = {"label": "Group", "code": "codigoGrupo", "name": "nomeGrupo"}
    classification = {"label": "Class", "code": "codigoClasse", "name": "nomeClasse"}
    return {
        "Generic CSV": generic,
        "CATMAT": {
            **base,
            "code": "codigoItem",
            "description": "descricaoItem",
            "nature_default": "GOODS",
            "levels": [group, classification, {"label": "PDM", "code": "codigoPdm", "name": "nomePdm"}],
            "metadata": ["codigoNcm", "aplicaMargemPreferencia", "dataHoraAtualizacao"],
        },
        "CATSER": {
            **base,
            "code": "codigoServico",
            "description": "nomeServico",
            "nature_default": "SERVICES",
            "status": "statusServico",
            "status_values": {"True": True, "False": False},
            "levels": [group, {**classification, "strip_decimal_zero": True}],
        },
    }


def require(actor, action="read", *, shared=False):
    if not current_availability().allows(("acquisition-catalogs",)):
        raise PermissionDenied(_("Acquisition catalogs are disabled."))
    if not has_action_capability(actor, CAPABILITY, action, unit_id="" if shared else None):
        raise PermissionDenied(_("You do not have permission for this catalog operation."))


def validate_profile(mapping):
    if not isinstance(mapping, dict):
        raise ValidationError(_("The import profile must be an object."))
    result = deepcopy(mapping)
    for key in ("encoding", "delimiter", "code", "description", "nature", "nature_default", "status"):
        if key in result and not isinstance(result[key], str):
            raise ValidationError(_("Column names and format settings must be text."))
    if not isinstance(result.get("nature_values", {}), dict) or any(
        not isinstance(k, str) or v not in ("GOODS", "SERVICES")
        for k, v in result.get("nature_values", {}).items()
    ):
        raise ValidationError(_("Nature mappings must resolve to goods or services."))
    try:
        # Binary codecs such as base64 or zlib exist but cannot read a text file.
        text_encoding = codecs.lookup(result.get("encoding", "utf-8-sig"))._is_text_encoding
    except LookupError:
        text_encoding = False
    if not text_encoding:
        raise ValidationError(_("Unknown file encoding."))
    if len(result.get("delimiter", ";")) != 1 or result.get("delimiter", ";") in '\r\n"':
        raise ValidationError(_("Choose a single valid delimiter."))
    for field in ("code", "description"):
        if not isinstance(result.get(field), str) or not result[field].strip():
            raise ValidationError(_("Map both code and description columns."))
    levels = result.get("levels", [])
    if not isinstance(levels, list) or not 1 <= len(levels) <= 10:
        raise ValidationError(_("Map between one and ten classification levels."))
    for level in levels:
        if not isinstance(level, dict) or any(
            not isinstance(level.get(k), str) or not level[k].strip() for k in ("label", "code", "name")
        ):
            raise ValidationError(_("Each level needs a label, code column and name column."))
        if type(level.get("strip_decimal_zero", False)) is not bool:
            raise ValidationError(_("Code transformations must be explicitly enabled or disabled."))
        if len(level["label"]) > 150:
            raise ValidationError(_("Level labels must not exceed 150 characters."))
    if not result.get("nature") and result.get("nature_default") not in ("GOODS", "SERVICES"):
        raise ValidationError(_("Map a nature column or choose goods/services as default."))
    statuses = result.get("status_values", {})
    if not isinstance(statuses, dict) or any(
        not isinstance(k, str) or type(v) is not bool for k, v in statuses.items()
    ):
        raise ValidationError(_("Status mappings must contain boolean values."))
    if result.get("status") and not statuses:
        raise ValidationError(_("Map the source status values."))
    if type(result.get("selectable_default", True)) is not bool:
        raise ValidationError(_("The default selection status must be boolean."))
    if not isinstance(result.get("metadata", []), list) or any(
        not isinstance(x, str) or not x.strip() for x in result.get("metadata", [])
    ):
        raise ValidationError(_("Metadata must be a list of column names."))
    return result


@transaction.atomic
def save_profile(actor, profile, values):
    require(actor, "import", shared=True)
    lock_graph()
    if not profile._state.adding:
        profile = AcquisitionImportProfile.objects.select_for_update().get(pk=profile.pk)
    profile.name = values["name"]
    profile.mapping = validate_profile(values["mapping"])
    profile.full_clean()
    try:
        with transaction.atomic():
            profile.save()
    except IntegrityError as exc:
        raise ValidationError({"name": _("An import profile with this name already exists.")}) from exc
    record_transition(profile, actor, "ACQUISITION_PROFILE_SAVE")
    return profile


@transaction.atomic
def save_catalog(actor, catalog, values):
    require(actor, "import", shared=True)
    lock_graph()
    if not catalog._state.adding:
        catalog = AcquisitionCatalog.objects.select_for_update().get(pk=catalog.pk)
        if (
            values.get("identifier", catalog.identifier) != catalog.identifier
            or values.get("nature", catalog.nature) != catalog.nature
        ):
            raise ValidationError(_("Catalog identity and nature cannot change."))
    for key in ("identifier", "name", "source", "nature", "history_years"):
        if key in values:
            setattr(catalog, key, values[key])
    catalog.full_clean()
    try:
        with transaction.atomic():
            catalog.save()
    except IntegrityError as exc:
        raise ValidationError({"identifier": _("A catalog with this identifier already exists.")}) from exc
    record_transition(catalog, actor, "ACQUISITION_CATALOG_SAVE")
    return catalog


BINARY_SIGNATURES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF8",
    b"\x7fELF",
    b"\xd0\xcf\x11\xe0",
)


def _looks_like_pe_binary(head: bytes) -> bool:
    """Detect DOS/PE executables starting with MZ without rejecting plain CSV text beginning with 'MZ'."""
    if not head.startswith(b"MZ"):
        return False
    return head.startswith(b"MZ\x90\x00") or any(byte < 9 or (13 < byte < 32) for byte in head[:64])


def validate_csv_upload(uploaded) -> None:
    """Validate that an uploaded catalog file is a CSV text file, not a binary or executable."""
    name = (getattr(uploaded, "name", "") or "").lower()
    if name and not name.endswith(".csv"):
        raise ValidationError(_("Send a file in CSV format."))
    head = uploaded.read(1024)
    if hasattr(uploaded, "seek"):
        uploaded.seek(0)
    if (
        any(head.startswith(sig) for sig in BINARY_SIGNATURES)
        or _looks_like_pe_binary(head)
        or (b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff")))
    ):
        raise ValidationError(_("The uploaded file does not appear to be a CSV text file."))


def upload(actor, catalog, uploaded, profile):
    require(actor, "import", shared=True)
    validate_csv_upload(uploaded)
    mapping = validate_profile(profile.mapping)
    digest = hashlib.sha256()
    size = 0
    with TemporaryFile() as temporary:
        for chunk in uploaded.chunks():
            size += len(chunk)
            if size > settings.ACQUISITION_UPLOAD_MAX_BYTES:
                raise ValidationError(_("The catalog exceeds the configured upload limit."))
            digest.update(chunk)
            temporary.write(chunk)
        if not size:
            raise ValidationError(_("The catalog file is empty."))
        source_hash = digest.hexdigest()
        profile_hash = hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()
        existing = catalog.versions.filter(source_hash=source_hash, profile_hash=profile_hash).first()
        if existing:
            existing._reused = True
            return existing
        # Stream up to 256 MiB to storage/S3 before taking global advisory locks.
        temporary.seek(0)
        version = AcquisitionCatalogVersion(
            catalog=catalog,
            source_hash=source_hash,
            source_name=_sanitize_filename(uploaded.name),
            profile_snapshot=mapping,
            created_by=actor,
        )
        version.source_file.save(f"{version.pk}.csv", File(temporary), save=False)
        try:
            with transaction.atomic():
                lock_graph()
                catalog = AcquisitionCatalog.objects.select_for_update().get(pk=catalog.pk)
                existing = catalog.versions.filter(
                    source_hash=source_hash,
                    profile_hash=profile_hash,
                ).first()
                if existing:
                    version.source_file.delete(save=False)
                    existing._reused = True
                    return existing
                version.catalog = catalog
                version.save()
                BackgroundJob.enqueue(
                    "acquisition.import",
                    {"version_id": str(version.pk)},
                    unique_key=f"acquisition.import:{version.pk}",
                )
                record_transition(version, actor, "ACQUISITION_UPLOAD")
        except Exception:
            version.source_file.delete(save=False)
            raise
    version._reused = False
    return version


def _fatal_messages(exc):
    """The messages of a validation error, lazy ones kept lazy so they can be stored as recipes."""
    errors = getattr(exc, "error_list", None) or [ValidationError(text) for text in exc.messages]
    return [error.message % error.params if error.params else error.message for error in errors]


def _profile_for_columns(profile, headers, report):
    """The profile without the trailing classification levels the file leaves out (they are empty).

    A level missing between present ones is kept, so it is reported as a missing column instead of
    moving the deeper levels up under another parent.
    """
    present = set(headers)
    levels = profile["levels"]
    last = max(
        (n for n, level in enumerate(levels) if level["code"] in present or level["name"] in present),
        default=0,
    )
    if levels[last + 1 :]:
        report["skipped_levels"] = [{"label": level["label"]} for level in levels[last + 1 :]]
    return {**profile, "levels": levels[: last + 1]}


def _require_columns(profile, headers):
    repeated = sorted({name for name in headers if headers.count(name) > 1})
    missing = sorted(_columns(profile) - set(headers))
    problems = []
    if repeated:
        problems.append(
            format_lazy(gettext_lazy("The file repeats the columns: {columns}."), columns=", ".join(repeated))
        )
    if missing:
        problems.append(
            format_lazy(gettext_lazy("The file lacks the columns: {columns}."), columns=", ".join(missing))
        )
    if problems:
        raise ValidationError(problems)


def _columns(profile):
    return set(
        [
            profile["code"],
            profile["description"],
            *profile.get("metadata", []),
            *[profile[k] for k in ("status", "nature") if profile.get(k)],
            *[level[key] for level in profile["levels"] for key in ("code", "name")],
        ]
    )


def classification_path_hash(path) -> str:
    from core.native import classification_path_hash_native

    native = classification_path_hash_native(path)
    if native is not None:
        return native
    return hashlib.sha256(json.dumps(path, ensure_ascii=False).encode()).hexdigest()


def _parse_row(row, profile, version, nodes):
    if None in row or any(value is None for value in row.values()):
        raise ValidationError(gettext_lazy("Row has an incorrect number of columns."))
    code, description = row[profile["code"]], row[profile["description"]]
    if not normalize(code) or not normalize(description):
        raise ValidationError(gettext_lazy("Code and description are required."))
    if len(normalize(code)) > 255:
        raise ValidationError(gettext_lazy("Item codes must not exceed 255 characters."))
    nature = row[profile["nature"]] if profile.get("nature") else profile["nature_default"]
    nature = profile.get("nature_values", {}).get(nature, nature)
    if nature not in ("GOODS", "SERVICES") or version.catalog.nature not in ("MIXED", nature):
        raise ValidationError(gettext_lazy("Item nature is incompatible with the catalog."))
    selectable = profile.get("selectable_default", True)
    if profile.get("status"):
        status = row[profile["status"]]
        if status not in profile["status_values"]:
            raise ValidationError(
                percent_lazy(gettext_lazy("Unknown source status: %(status)s"), status=status)
            )
        selectable = profile["status_values"][status]
    parent, path = None, []
    row_nodes = {}
    saw_blank = False
    for level in profile["levels"]:
        raw_code, name = row[level["code"]], row[level["name"]]
        if not normalize(raw_code) and not normalize(name):
            saw_blank = True
            continue
        if saw_blank:
            raise ValidationError(gettext_lazy("Intermediate classification levels cannot be blank."))
        if not normalize(raw_code) or not normalize(name):
            raise ValidationError(gettext_lazy("Classification code and name must occur together."))
        node_code = normalize(raw_code)
        if level.get("strip_decimal_zero") and node_code.endswith(".0"):
            node_code = node_code[:-2]
        path = [*path, node_code]
        path_hash = classification_path_hash(path)
        node = nodes.get(path_hash) or row_nodes.get(path_hash)
        if node:
            if (
                normalize(node.name) != normalize(name)
                or node.code != raw_code
                or node.label != level["label"]
            ):
                raise ValidationError(gettext_lazy("Conflicting classification names or normalized codes."))
        else:
            node = AcquisitionClassification(
                version=version,
                parent=parent,
                code=raw_code,
                name=name,
                label=level["label"],
                depth=len(path),
                path=path,
                path_hash=path_hash,
            )
            row_nodes[path_hash] = node
        parent = node
    if parent is None:
        raise ValidationError(gettext_lazy("At least one classification is required."))
    item = AcquisitionCatalogItem(
        version=version,
        classification=parent,
        code=code,
        description=description,
        normalized_code=normalize(code),
        normalized_description=normalize(description),
        nature=nature,
        selectable=selectable,
        metadata={key: row[key] for key in profile.get("metadata", [])},
    )
    return item, row_nodes


def import_version(version_id):
    version = AcquisitionCatalogVersion.objects.select_related("catalog").get(pk=version_id)
    if version.state in ("READY", "PUBLISHED", "INVALID"):
        return {"state": version.state}
    nodes = {node.path_hash: node for node in AcquisitionClassification.objects.filter(version=version)}
    # Checkpoints and their rows are committed together; a retried job skips completed rows.
    report = {"errors": [], "error_count": 0, **(version.report or {})}
    try:
        # A profile snapshot taken before a rule was tightened ends the version, not the job.
        profile = validate_profile(version.profile_snapshot)
        encoding = profile.get("encoding", "utf-8-sig")
        delimiter = profile.get("delimiter", ";")
        with version.source_file.open("rb") as source:
            with io.TextIOWrapper(source, encoding=encoding, newline="") as stream:
                reader = csv.DictReader(stream, delimiter=delimiter, strict=True)
                headers = reader.fieldnames or []
                profile = _profile_for_columns(profile, headers, report)
                _require_columns(profile, headers)
                batch, pending_nodes, batch_codes = [], [], set()
                checkpoint = version.processed_rows
                for number, row in enumerate(reader, 1):
                    if number <= checkpoint:
                        continue
                    try:
                        item, row_nodes = _parse_row(row, profile, version, nodes)
                        if item.normalized_code in batch_codes:
                            raise ValidationError(gettext_lazy("Duplicate item code."))
                        nodes.update(row_nodes)
                        pending_nodes.extend(row_nodes.values())
                        batch_codes.add(item.normalized_code)
                        batch.append(item)
                    except ValidationError as exc:
                        report["error_count"] += 1
                        if len(report["errors"]) < 200:
                            row_messages = _fatal_messages(exc)
                            report["errors"].append(
                                {
                                    "line": reader.line_num,
                                    "field": "row",
                                    "message": "; ".join(str(msg) for msg in row_messages),
                                    "message_i18n": [freeze_text(msg) for msg in row_messages],
                                }
                            )
                    if number % BATCH_SIZE == 0:
                        _save_import_batch(version, checkpoint, number, batch, pending_nodes, report)
                        checkpoint = number
                        batch, pending_nodes, batch_codes = [], [], set()
                number = locals().get("number", checkpoint)
                if number > checkpoint:
                    _save_import_batch(version, checkpoint, number, batch, pending_nodes, report)
        with transaction.atomic():
            lock_graph()
            current = AcquisitionCatalogVersion.objects.select_for_update().get(pk=version.pk)
            if current.state in ("READY", "PUBLISHED", "INVALID"):
                return {"state": current.state}
            current.state = "INVALID" if report["error_count"] or not current.processed_rows else "READY"
            if not current.processed_rows:
                report = {**report, "fatal": NO_DATA_ROWS, "fatal_i18n": [NO_DATA_ROWS]}
            current.report = {
                **report,
                "items": AcquisitionCatalogItem.objects.filter(version=current).count(),
            }
            current.save(update_fields=["state", "report", "updated_at"])
        return {"state": current.state, "rows": number}
    except (UnicodeError, csv.Error, ValidationError) as exc:
        # Validation failures are terminal; I/O/database failures are retried by the worker.
        if isinstance(exc, ValidationError):
            messages = _fatal_messages(exc)
        else:
            messages = [
                format_lazy(
                    gettext_lazy(
                        "The file could not be read ({detail}). Check the encoding and the delimiter of the import profile."
                    ),
                    detail=str(exc),
                )
            ]
        # The text serves old readers; the recipes render in the language of whoever opens the page.
        with transaction.atomic():
            lock_graph()
            current = AcquisitionCatalogVersion.objects.select_for_update().get(pk=version.pk)
            if current.state in ("READY", "PUBLISHED", "INVALID"):
                return {"state": current.state}
            current.state = "INVALID"
            current.report = {
                **report,
                "fatal": " ".join(str(message) for message in messages),
                "fatal_i18n": [freeze_text(message) for message in messages],
            }
            current.save(update_fields=["state", "report", "updated_at"])
        return {"state": "INVALID"}


def _save_import_batch(version, expected, number, batch, nodes, report):
    with transaction.atomic():
        lock_graph()
        current = AcquisitionCatalogVersion.objects.select_for_update().get(pk=version.pk)
        if current.processed_rows != expected or current.state not in ("QUEUED", "PROCESSING"):
            raise RuntimeError("Another worker advanced this import; retry from the checkpoint.")
        duplicates = set(
            AcquisitionCatalogItem.objects.filter(
                version=version, normalized_code__in=[i.normalized_code for i in batch]
            ).values_list("normalized_code", flat=True)
        )
        if duplicates:
            report["error_count"] += len(duplicates)
            if len(report["errors"]) < 200:
                dup_message = gettext_lazy("Duplicate codes in earlier rows.")
                report["errors"].append(
                    {
                        "line": number + 1,
                        "field": "code",
                        "message": str(dup_message),
                        "message_i18n": [freeze_text(dup_message)],
                        "codes": sorted(duplicates)[:10],
                    }
                )
        for depth in range(1, 11):
            AcquisitionClassification.objects.bulk_create(
                [node for node in nodes if node.depth == depth], batch_size=BATCH_SIZE
            )
        AcquisitionCatalogItem.objects.bulk_create(
            [item for item in batch if item.normalized_code not in duplicates], batch_size=BATCH_SIZE
        )
        record_transition(
            current,
            None,
            "ACQUISITION_IMPORT_BATCH",
            metadata={
                "from_row": expected + 1,
                "to_row": number,
                "items": len(batch) - len(duplicates),
                "source_hash": current.source_hash,
            },
        )
        current.processed_rows = number
        current.state = "PROCESSING"
        current.report = report
        current.save(update_fields=["processed_rows", "state", "report", "updated_at"])


def compatibility_scope(version, cutoff_date=None):
    cutoff = version.cutoff_date if cutoff_date is None else cutoff_date
    operation = AcquisitionOperation.objects.filter(
        item_id=OuterRef("pk"), effective_on__lte=timezone.localdate()
    ).order_by("-effective_on", "-created_at", "-pk")
    return (
        AcquisitionItem.objects.filter(original_item__version__catalog=version.catalog)
        .annotate(current_operation=Subquery(operation.values("status")[:1]))
        .filter(
            Q(reference_date__gte=cutoff)
            | Q(current_operation__in=["OPEN", "SUSPENDED"])
            | Q(current_operation__isnull=True)
            | Q(contract__active=True) & ~Q(contract__status="CLOSED")
        )
    )


def preview(actor, version):
    require(actor, "publish", shared=True)
    if version.state != "READY":
        raise ValidationError(_("Only validated unpublished versions have a publication preview."))
    candidates = compatibility_scope(version, cutoff_date=_cutoff_date(version.catalog)).exclude(
        original_item__version=version
    )
    latest = AcquisitionCompatibility.objects.filter(
        acquisition_id=OuterRef("pk"), target__isnull=False
    ).order_by("-version__published_at", "-version_id")
    candidates = candidates.annotate(
        source_code=Coalesce(
            Subquery(latest.values("target__normalized_code")[:1]), "original_item__normalized_code"
        ),
        source_description=Coalesce(
            Subquery(latest.values("target__normalized_description")[:1]),
            "original_item__normalized_description",
        ),
    )
    exact_matches = AcquisitionCatalogItem.objects.filter(
        version=version,
        normalized_code=OuterRef("source_code"),
        normalized_description=OuterRef("source_description"),
        selectable=True,
    )
    automatic = candidates.annotate(matched=Exists(exact_matches)).filter(matched=True).count()
    affected = candidates.count()
    previous = AcquisitionCatalogItem.objects.filter(version=version.catalog.current_version)
    incoming = AcquisitionCatalogItem.objects.filter(version=version)
    same_code = incoming.filter(normalized_code=OuterRef("normalized_code"))
    exact = same_code.filter(normalized_description=OuterRef("normalized_description"))
    return {
        "new": incoming.annotate(found=Exists(previous.filter(normalized_code=OuterRef("normalized_code"))))
        .filter(found=False)
        .count(),
        "removed": previous.annotate(found=Exists(same_code)).filter(found=False).count(),
        "changed": previous.annotate(found=Exists(same_code), exact=Exists(exact))
        .filter(found=True, exact=False)
        .count(),
        "inactivated": previous.filter(selectable=True)
        .annotate(found=Exists(same_code.filter(selectable=False)))
        .filter(found=True)
        .count(),
        "reclassified": previous.annotate(
            found=Exists(same_code.exclude(classification__path_hash=OuterRef("classification__path_hash")))
        )
        .filter(found=True)
        .count(),
        "affected": affected,
        "automatic": automatic,
        "pending": affected - automatic,
    }


def _cutoff_date(catalog):
    today = timezone.localdate()
    year = today.year - catalog.history_years
    return date(year, today.month, min(today.day, calendar.monthrange(year, today.month)[1]))


def _with_cutoff(version):
    cloned = copy(version)
    cloned.cutoff_date = _cutoff_date(version.catalog)
    return cloned


@transaction.atomic
def publish(actor, version):
    require(actor, "publish", shared=True)
    lock_graph()
    catalog = AcquisitionCatalog.objects.select_for_update().get(pk=version.catalog_id)
    version = AcquisitionCatalogVersion.objects.select_for_update().get(pk=version.pk)
    if version.state != "READY":
        raise ValidationError(_("Only validated versions can be published."))
    if not AcquisitionCatalogItem.objects.filter(version=version).exists():
        raise ValidationError(_("Cannot publish a catalog version without items."))
    if catalog.versions.filter(compatibility_running=True).exists():
        raise ValidationError(_("Wait for the current automatic compatibility job to finish."))
    version.catalog = catalog
    version.cutoff_date = _cutoff_date(catalog)
    version.state, version.published_at, version.compatibility_running = "PUBLISHED", timezone.now(), True
    version.save()
    catalog.current_version = version
    catalog.save(update_fields=["current_version", "updated_at"])
    # The queue row is transactional and becomes visible to workers only after commit.
    BackgroundJob.enqueue(
        "acquisition.compatibility",
        {"version_id": str(version.pk)},
        unique_key=f"acquisition.compatibility:{version.pk}",
    )
    record_transition(version, actor, "ACQUISITION_PUBLISH", metadata={"cutoff": str(version.cutoff_date)})
    return version


def last_reference(acquisition):
    resolved = (
        acquisition.compatibilities.filter(target__isnull=False)
        .select_related("target")
        .order_by("-version__published_at", "-version_id")
        .first()
    )
    return resolved.target if resolved else acquisition.original_item


def _build_compatibility(acquisition, version, source, match):
    # An inactive match is no equivalent: someone decides it, as for an item without a match.
    target = match if match and match.selectable else None
    return AcquisitionCompatibility(
        acquisition=acquisition,
        version=version,
        source=source,
        target=target,
        result="AUTOMATIC" if target else "PENDING",
        reason=REASON_EXACT if target else REASON_INACTIVE if match else REASON_NO_MATCH,
    )


def _compatibility(acquisition, version):
    source = last_reference(acquisition)
    match = (
        AcquisitionCatalogItem.objects.filter(
            version=version,
            normalized_code=source.normalized_code,
            normalized_description=source.normalized_description,
        )
        .order_by("-selectable", "pk")
        .first()
    )
    return _build_compatibility(acquisition, version, source, match)


_DEFAULT_COMPATIBILITY = _compatibility


def reconcile(version_id):
    while True:
        with transaction.atomic():
            initial = AcquisitionCatalogVersion.objects.get(pk=version_id)
            lock_graph()
            catalog = AcquisitionCatalog.objects.select_for_update().get(pk=initial.catalog_id)
            version = AcquisitionCatalogVersion.objects.select_for_update().get(pk=version_id)
            if not version.compatibility_running:
                return {"processed": version.compatibility_count}
            if catalog.current_version_id != version.pk:
                raise ValidationError(_("The target catalog version is no longer current."))
            records = (
                compatibility_scope(version)
                .exclude(original_item__version=version)
                .exclude(compatibilities__version=version)
                .order_by("pk")
            )
            if version.compatibility_cursor:
                records = records.filter(pk__gt=version.compatibility_cursor)
            batch = list(records.select_related("original_item")[:BATCH_SIZE])
            if batch:
                if _compatibility is _DEFAULT_COMPATIBILITY:
                    batch_ids = [acquisition.pk for acquisition in batch]
                    latest_targets = {}
                    for link in (
                        AcquisitionCompatibility.objects.filter(
                            acquisition_id__in=batch_ids, target__isnull=False
                        )
                        .select_related("target")
                        .order_by("acquisition_id", "-version__published_at", "-version_id")
                    ):
                        if link.acquisition_id not in latest_targets:
                            latest_targets[link.acquisition_id] = link.target
                    sources = {
                        acquisition.pk: latest_targets.get(acquisition.pk, acquisition.original_item)
                        for acquisition in batch
                    }
                    codes = {source.normalized_code for source in sources.values()}
                    matches = {}
                    for candidate in AcquisitionCatalogItem.objects.filter(
                        version=version, normalized_code__in=codes
                    ).order_by("-selectable", "pk"):
                        matches.setdefault(
                            (candidate.normalized_code, candidate.normalized_description), candidate
                        )
                    rows = [
                        _build_compatibility(
                            acquisition,
                            version,
                            sources[acquisition.pk],
                            matches.get(
                                (
                                    sources[acquisition.pk].normalized_code,
                                    sources[acquisition.pk].normalized_description,
                                )
                            ),
                        )
                        for acquisition in batch
                    ]
                    AcquisitionCompatibility.objects.bulk_create(rows, ignore_conflicts=True)
                else:
                    for acquisition in batch:
                        _compatibility(acquisition, version).save()
                version.compatibility_cursor = batch[-1].pk
                version.compatibility_count += len(batch)
                record_transition(
                    version,
                    None,
                    "ACQUISITION_COMPATIBILITY_BATCH",
                    metadata={"count": len(batch), "cursor": str(batch[-1].pk)},
                )
            else:
                version.compatibility_running = False
            version.save(
                update_fields=[
                    "compatibility_running",
                    "compatibility_count",
                    "compatibility_cursor",
                    "updated_at",
                ]
            )


def scoped_actions(actor):
    cycles = scoped_planning_cycles(actor)
    restricted_ids = {cycle.pk for cycle in cycles if can_view_cycle(actor, cycle, restricted=True)}
    return PlanningAction.objects.filter(plan_revision__plan__cycle__in=cycles).filter(
        ~Q(visibility="RESTRICTED") | Q(plan_revision__plan__cycle_id__in=restricted_ids)
    )


def scoped_needs(actor):
    cycles = scoped_planning_cycles(actor)
    restricted_ids = {cycle.pk for cycle in cycles if can_view_cycle(actor, cycle, restricted=True)}
    return PlanningNeed.objects.filter(campaign__foundation__cycle__in=cycles).filter(
        ~Q(visibility="RESTRICTED") | Q(campaign__foundation__cycle_id__in=restricted_ids)
    )


def scoped_items(actor):
    require(actor)
    if not current_availability().allows(("acquisition-items",)):
        return AcquisitionItem.objects.none()
    contracts = scope_queryset(Contract.objects.all(), actor)
    actions = scoped_actions(actor)
    needs = scoped_needs(actor)
    lots = planning_value.visible(actor, ProcurementLot)
    # The contracts area also reads the items of lots it may award or has received on its contracts.
    awarding = planning_value.awardable_lots(actor)
    scope = active_unit_scope(actor)
    if scope is not None and (scope.unit_ids is not None or scope.content == "institutional"):
        procurements = PlanningProcurement.objects.filter(
            scope.query("demand__unit_id") | scope.query("participating_demands__unit_id")
        )
        awarding = awarding.filter(procurement__in=procurements)
    available = current_availability()
    if not available.allows(("contracts-register",)):
        contracts = contracts.none()
    if not available.allows(("planning-cycles",)):
        actions = actions.none()
        needs = needs.none()
        lots = lots.none()
        awarding = awarding.none()
    return AcquisitionItem.objects.filter(
        Q(contract__in=contracts)
        | Q(action__in=actions)
        | Q(need__in=needs)
        | Q(lot__in=lots)
        | Q(lot__in=awarding)
        | Q(lot__contract__in=contracts)
    ).select_related(
        "original_item__version__catalog__current_version",
        "original_item__classification",
        "contract",
        "action__plan_revision__plan__cycle",
        "need__campaign__foundation__cycle",
        "lot__procurement__demand",
    )


def parent_for(actor, kind, pk, *, write=False):
    require(actor)
    if not current_availability().allows(("acquisition-items",)):
        raise PermissionDenied(_("Acquisition items are disabled."))
    if kind == "contract":
        if not current_availability().allows(("contracts-register",)):
            raise PermissionDenied
        parent = scope_queryset(Contract.objects.all(), actor).get(pk=pk)
        if write:
            parent = Contract.objects.select_for_update().get(pk=parent.pk)
        if write and not has_action_capability(
            actor, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(parent.unit_id)
        ):
            raise PermissionDenied
        return parent
    if kind == "need":
        if not current_availability().allows(("planning-cycles",)):
            raise PermissionDenied
        parent = scoped_needs(actor).select_related("campaign__foundation__cycle", "unit").get(pk=pk)
        if write:
            parent = PlanningNeed.objects.select_for_update().get(pk=parent.pk)
            ensure_need_contributor(actor, parent.campaign, parent.unit)
            ensure_need_campaign_collecting(parent.campaign, need=parent)
            if parent.requester_id != actor.pk or parent.state not in ("DRAFT", "RETURNED"):
                raise PermissionDenied
        return parent
    if kind == "lot":
        if not current_availability().allows(("planning-cycles",)):
            raise PermissionDenied
        parent = planning_value.visible(actor, ProcurementLot).select_related("procurement").get(pk=pk)
        if write:
            planning_value.require(actor, parent)
            procurement = PlanningProcurement.objects.select_for_update().get(pk=parent.procurement_id)
            parent = (
                ProcurementLot.objects.select_for_update().select_related("procurement").get(pk=parent.pk)
            )
            if parent.state != "OPEN" or procurement.state not in ("PLANNED", "PREPARATION"):
                raise ValidationError(_("Organize lot items before supplier selection."))
        return parent
    if kind != "action" or not current_availability().allows(("planning-cycles",)):
        raise PermissionDenied
    parent = (
        scoped_actions(actor)
        .select_related("plan_revision__plan__cycle")
        .get(pk=pk, plan_revision__plan__cycle__in=scoped_planning_cycles(actor))
    )
    if write:
        revision = ICTPlanRevision.objects.select_for_update().get(pk=parent.plan_revision_id)
        ensure_cycle_manager(actor, parent.plan_revision.plan.cycle)
        if revision.state not in ("DRAFT", "RETURNED"):
            raise ValidationError(_("The contents of this plan cannot be changed in this state."))
    return parent


@transaction.atomic
def save_item(actor, item, values):
    require(actor)
    new = item._state.adding
    values = dict(values)
    sources = values.pop("sources", None)
    if new:
        original = values.get("original_item")
        if original is None:
            raise ValidationError(_("Select an eligible item from the current catalog version."))
        present_parents = [k for k in ("contract", "need", "lot", "action") if values.get(k) is not None]
        if len(present_parents) != 1:
            raise ValidationError(_("Select exactly one need, action, lot or contract."))
        kind = present_parents[0]
        parent = values[kind]
    else:
        original = item.original_item
        kind = (
            "contract" if item.contract_id else "need" if item.need_id else "lot" if item.lot_id else "action"
        )
        parent = getattr(item, kind)
    if values.get("expense_nature") and (new or values["expense_nature"] != item.expense_nature):
        # Legacy free-text classifications stay readable until someone edits them.
        values["expense_nature"] = normalize_expense_nature(values["expense_nature"])
    if kind == "lot":
        from governance.services import architecture

        # Lot commands take the planning lock before any catalog or row lock.
        architecture.lock()
    elif sources is not None:
        raise ValidationError(_("Only lot items consolidate planned items."))
    lock_graph()
    catalog = AcquisitionCatalog.objects.select_for_update().get(pk=original.version.catalog_id)
    if parent is None:
        raise ValidationError(_("Select exactly one need, action, lot or contract."))
    parent_for(actor, kind, parent.pk, write=True)
    if new and (original.version_id != catalog.current_version_id or not original.selectable):
        raise ValidationError(_("Select an eligible item from the current catalog version."))
    if not new:
        item = scoped_items(actor).select_for_update(of=("self",)).get(pk=item.pk)
        for field_name in (
            "original_item",
            "contract",
            "action",
            "need",
            "lot",
            "source_item",
            "planned_item",
            "predecessor",
        ):
            if field_name in values:
                incoming = values[field_name]
                incoming_id = incoming.pk if hasattr(incoming, "pk") else incoming
                if incoming_id != getattr(item, f"{field_name}_id"):
                    raise ValidationError(_("Acquisition provenance is immutable."))
    planned = values.get("planned_item", item.planned_item)
    if (
        planned
        and not scoped_items(actor)
        .filter(Q(action__isnull=False) | Q(lot__isnull=False), pk=planned.pk)
        .exists()
    ):
        raise PermissionDenied(_("The planned source item is not accessible."))
    source = values.get("source_item", item.source_item)
    if source and not scoped_items(actor).filter(pk=source.pk, need__isnull=False).exists():
        raise PermissionDenied
    if new and source and (kind != "action" or not parent.needs.filter(pk=source.need_id).exists()):
        raise ValidationError(_("The source need must be linked to this action."))
    if new and source:
        attach_current([source])
        if not source.current_item or source.current_item.pk != original.pk:
            raise ValidationError(_("Select the current classification of the source need item."))
        values = {
            **{field: getattr(source, field) for field in (*BOUND_FIELDS, *QUALIFICATION_FIELDS)},
            **values,
            "original_item": source.original_item,
        }
    if kind == "contract" and any(values.get(k) not in (None, "", "UNKNOWN") for k in BOUND_FIELDS):
        raise ValidationError(_("Record contractual limits through supply conditions."))
    if kind == "contract" and any(values.get(k) not in (None, "") for k in QUALIFICATION_FIELDS):
        raise ValidationError(_("Contract items keep the qualification of their planned source."))
    if kind == "lot":
        # A lot item's maximum is the consolidated planned quantity, never typed directly.
        values.pop("maximum_state", None)
        values.pop("maximum_quantity", None)
        if not new and sources is not None and item.sources.exclude(source__in=scoped_items(actor)).exists():
            raise ValidationError(
                _(
                    "This lot item consolidates planned items outside your access and its sources cannot be replaced."
                )
            )
    if kind == "lot" and not new and sources is None and values.get("unit", item.unit) != item.unit:
        if item.sources.exclude(source__in=scoped_items(actor)).exists():
            raise ValidationError(
                _(
                    "This lot item consolidates planned items outside your access and its unit cannot be changed."
                )
            )
        # A new unit must still match every consolidated planned item.
        sources = [(row.source, row.quantity) for row in item.sources.select_related("source")]
    if kind == "lot" and (new or sources is not None):
        classification = original
        if not new:
            attach_current([item])
            classification = item.current_item
        sources = _check_sources(
            actor, item, parent, classification, values.get("unit", item.unit), sources or []
        )
        total_quantity = sum(q for _source, q in sources)
        if total_quantity >= Decimal("1e18"):
            raise ValidationError(_("The consolidated quantity exceeds the allowed limit."))
        values.update(maximum_state="DEFINED", maximum_quantity=total_quantity)
    for name in (
        *BOUND_FIELDS,
        *QUALIFICATION_FIELDS,
        "lot",
        "need",
        "source_item",
        "original_item",
        "contract",
        "action",
        "planned_item",
        "description",
        "reference_date",
    ):
        if name in values:
            setattr(item, name, values[name])
    item.full_clean()
    item.save()
    if kind == "lot" and sources is not None:
        item.sources.all().delete()
        AcquisitionItemSource.objects.bulk_create(
            AcquisitionItemSource(item=item, source=source_item, quantity=quantity)
            for source_item, quantity in sources
        )
    if new and source:
        AcquisitionCompatibility.objects.bulk_create(
            [
                AcquisitionCompatibility(
                    acquisition=item,
                    version=link.version,
                    source=link.source,
                    target=link.target,
                    result=link.result,
                    reason=link.reason,
                    decided_by=link.decided_by,
                )
                for link in source.compatibilities.all()
            ]
        )
    _ensure_current_reference(item, catalog)
    record_transition(item, actor, "ACQUISITION_SAVE")
    return item


def _lineage(item):
    ids, cursor = {item.pk}, item
    while cursor.predecessor_id and cursor.predecessor_id not in ids:
        ids.add(cursor.predecessor_id)
        cursor = cursor.predecessor
    return ids


def _check_sources(actor, item, lot, classification, unit, sources):
    """Validate planned quantities consolidated into one lot item."""
    if not sources:
        raise ValidationError(_("Link at least one planned item to the lot item."))
    unit = (unit or "").strip()
    if not unit:
        raise ValidationError({"unit": _("A unit is required for quantities.")})
    allowed = set()
    for action in PlanningAction.objects.filter(procurement_allocations__procurement=lot.procurement_id):
        allowed |= action_lineage(action)
    rows = []
    if len({source.pk for source, _quantity in sources}) != len(sources):
        raise ValidationError(_("Consolidate each planned item only once in the lot item."))
    ordered_sources = sorted(sources, key=lambda pair: pair[0].pk)
    for source, quantity in ordered_sources:
        source = scoped_items(actor).select_for_update(of=("self",)).filter(pk=source.pk).first()
        if not source or not source.action_id:
            raise PermissionDenied(_("The planned source item is not accessible."))
        if source.action.plan_revision.state != "APPROVED" or not action_lineage(source.action) & allowed:
            raise ValidationError(
                _("The planned item must belong to an approved action allocated to this procurement.")
            )
        attach_current([source])
        if (
            not classification
            or not source.current_item
            or source.current_item.pk != classification.pk
            or source.unit != unit
        ):
            raise ValidationError(_("Consolidate only items with the same current classification and unit."))
        try:
            qty = Decimal(quantity) if quantity is not None else None
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValidationError(_("Supply a positive quantity for each planned item.")) from exc
        if qty is None or not qty.is_finite() or qty <= 0:
            raise ValidationError(_("Supply a positive quantity for each planned item."))
        DecimalValidator(24, 6)(qty)
        if source.maximum_state == LimitState.DEFINED:
            committed = (
                AcquisitionItemSource.objects.filter(
                    source_id__in=_lineage(source),
                    item__lot__state__in=["OPEN", "AWARDED"],
                )
                .exclude(item__lot__procurement__state="CANCELLED")
                .exclude(item_id=item.pk)
                .aggregate(total=Sum("quantity"))["total"]
                or 0
            )
            if committed + qty > source.maximum_quantity:
                raise ValidationError(_("The lots exceed the planned maximum quantity of this item."))
        rows.append((source, qty))
    return rows


@transaction.atomic
def resolve(actor, version, acquisition_ids, target, reason):
    require(actor, "execute")
    reason = reason.strip()
    if not reason or not acquisition_ids or len(acquisition_ids) > 1000:
        raise ValidationError(_("Provide a reason and between one and 1000 acquisition items."))
    lock_graph()
    catalog = AcquisitionCatalog.objects.select_for_update().get(pk=version.catalog_id)
    if catalog.current_version_id != version.pk:
        raise ValidationError(_("The catalog changed. Refresh before deciding."))
    if target and (target.version_id != version.pk or not target.selectable):
        raise ValidationError(_("Select an eligible replacement in the current version."))
    unique_ids = sorted(set(acquisition_ids))
    preview_records = list(scoped_items(actor).filter(pk__in=unique_ids).order_by("pk"))
    if len(preview_records) != len(unique_ids):
        raise PermissionDenied(_("Some acquisition items are not accessible."))
    contract_ids = sorted({item.contract_id for item in preview_records if item.contract_id})
    if contract_ids:
        # Lock parent contracts before items in sorted PK order to match save_item().
        list(Contract.objects.filter(pk__in=contract_ids).order_by("pk").select_for_update())
    records = list(
        scoped_items(actor).filter(pk__in=unique_ids).order_by("pk").select_for_update(of=("self",))
    )
    if len(records) != len(unique_ids):
        raise PermissionDenied(_("Some acquisition items are not accessible."))
    results = []
    for item in records:
        if item.original_item.version.catalog_id != catalog.pk:
            raise ValidationError(_("The acquisition belongs to another catalog."))
        # This external annotation must not rewrite approved plan content.
        if item.contract_id:
            if not has_action_capability(actor, CAPABILITY, "execute", unit_id=str(item.contract.unit_id)):
                raise PermissionDenied
            parent_for(actor, "contract", item.contract_id, write=True)
        elif item.lot_id:
            lead_unit = item.lot.procurement.demand.unit_id
            if not has_action_capability(actor, CAPABILITY, "execute", unit_id=str(lead_unit)):
                raise PermissionDenied
            planning_value.require(actor, item.lot)
        else:
            cycle = (
                item.action.plan_revision.plan.cycle
                if item.action_id
                else item.need.campaign.foundation.cycle
            )
            if not _has_cycle_capability(actor, cycle, CAPABILITY, action="execute"):
                raise PermissionDenied
            ensure_cycle_manager(actor, cycle)
        previous = item.compatibilities.filter(version=version).first()
        source = previous.source if previous else last_reference(item)
        result, _created = AcquisitionCompatibility.objects.update_or_create(
            acquisition=item,
            version=version,
            defaults={
                "source": source,
                "target": target,
                "result": "MANUAL" if target else "NO_EQUIVALENT",
                "reason": reason,
                "decided_by": actor,
            },
        )
        record_transition(
            result,
            actor,
            "ACQUISITION_RESOLVE",
            metadata={
                "previous_target": str(previous.target_id) if previous else "",
                "target": str(target.pk) if target else "",
                "reason": reason,
            },
        )
        results.append(result)
    return results


def attach_current(records):
    records = list(records)
    if not records:
        return []
    closed = set(
        AcquisitionOperation.objects.filter(
            item__in=records,
            status__in=["CLOSED", "CANCELLED"],
            pk=Subquery(
                AcquisitionOperation.objects.filter(
                    item_id=OuterRef("item_id"), effective_on__lte=timezone.localdate()
                )
                .order_by("-effective_on", "-created_at", "-pk")
                .values("pk")[:1]
            ),
        ).values_list("item_id", flat=True)
    )
    current_version_ids = {
        item.original_item.version.catalog.current_version_id
        for item in records
        if item.original_item.version.catalog.current_version_id
    }
    decisions = (
        {
            (row.acquisition_id, row.version_id): row
            for row in AcquisitionCompatibility.objects.filter(
                acquisition__in=records, version_id__in=current_version_ids
            ).select_related("target__classification")
        }
        if current_version_ids
        else {}
    )
    for item in records:
        version = item.original_item.version.catalog.current_version_id
        decision = decisions.get((item.pk, version))
        item.current_item = (
            item.original_item
            if version == item.original_item.version_id
            else decision.target
            if decision
            else None
        )
        item.compatibility_label = (
            _("Original version is current")
            if version == item.original_item.version_id
            else decision.get_result_display()
            if decision
            else _("Awaiting compatibility")
        )
        current = item.original_item.version.catalog.current_version
        if (
            current
            and not decision
            and version != item.original_item.version_id
            and current.cutoff_date
            and item.reference_date < current.cutoff_date
            and item.pk in closed
            and (not item.contract_id or not item.contract.active or item.contract.status == "CLOSED")
        ):
            item.compatibility_label = _("Outside the automatic history window")
    return records


def clone_action_items(source, target, need_by_key):
    _clone_items(source, target, "action", need_by_key)


def clone_need_items(source, target):
    _clone_items(source, target, "need")


def _cloned_source(source_item, need_by_key):
    """The need item an action item copy comes from: an annual review copies the needs too."""
    if not source_item or not need_by_key:
        return source_item
    need = need_by_key.get((str(source_item.need.unit_id), source_item.need.code))
    if need is None or need.pk == source_item.need_id:
        return source_item
    return need.acquisition_items.filter(predecessor=source_item).first() or source_item


def _clone_items(source, target, kind, need_by_key=None):
    for item in source.acquisition_items.select_related("source_item__need"):
        clone = AcquisitionItem.objects.create(
            **{kind: target},
            original_item=item.original_item,
            predecessor=item,
            description=item.description,
            reference_date=item.reference_date,
            source_item=_cloned_source(item.source_item, need_by_key),
            **{field: getattr(item, field) for field in (*BOUND_FIELDS, *QUALIFICATION_FIELDS)},
        )
        BackgroundJob.enqueue(
            "acquisition.item_compatibility",
            {"item_id": str(clone.pk)},
            unique_key=f"acquisition.item_compatibility:{clone.pk}",
        )
        AcquisitionCompatibility.objects.bulk_create(
            [
                AcquisitionCompatibility(
                    acquisition=clone,
                    version=link.version,
                    source=link.source,
                    target=link.target,
                    result=link.result,
                    reason=link.reason,
                    decided_by=link.decided_by,
                )
                for link in item.compatibilities.all()
            ]
        )


def action_snapshot(parent):
    """Approved content for an action or need, excluding operational events."""
    return [
        {
            "id": str(item.pk),
            "catalog": item.original_item.version.catalog.identifier,
            "version": str(item.original_item.version_id),
            "code": item.original_item.code,
            "official_description": item.original_item.description,
            "description": item.description,
            "reference_date": str(item.reference_date),
            # Removed legacy field; kept blank so approved plan hashes still match.
            "state": "",
            **(
                {
                    "estimates": {
                        field: str(getattr(item, field)) if getattr(item, field) is not None else None
                        for field in BOUND_FIELDS
                    }
                }
                if item.unit
                or any(
                    getattr(item, field) != "UNKNOWN"
                    for field in ("minimum_state", "maximum_state", "amount_state")
                )
                else {}
            ),
            # Emitted only when filled so earlier approved hashes stay valid.
            **(
                {
                    "qualification": {
                        field: str(getattr(item, field)) if getattr(item, field) is not None else None
                        for field in QUALIFICATION_FIELDS
                    }
                }
                if any(getattr(item, field) not in (None, "") for field in QUALIFICATION_FIELDS)
                else {}
            ),
        }
        for item in parent.acquisition_items.all()
    ]


def in_classification(queryset, node):
    return queryset.filter(
        version_id=node.version_id,
        **{f"classification__path__{index}": value for index, value in enumerate(node.path)},
    )


def _ensure_current_reference(item, catalog):
    version = catalog.current_version
    if (
        version
        and item.original_item.version_id != version.pk
        and compatibility_scope(version).filter(pk=item.pk).exists()
        and not item.compatibilities.filter(version=version).exists()
    ):
        _compatibility(item, version).save()


@transaction.atomic
def reconcile_item(item_id):
    item = AcquisitionItem.objects.select_related("original_item__version").get(pk=item_id)
    lock_graph()
    catalog = AcquisitionCatalog.objects.select_for_update().get(pk=item.original_item.version.catalog_id)
    item = AcquisitionItem.objects.select_for_update().get(pk=item_id)
    _ensure_current_reference(item, catalog)
    return {"item_id": str(item.pk), "version_id": str(catalog.current_version_id)}
