"""Local per-instance SCF catalog translation service (UI, REST API, MCP, and upgrade sync)."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Count, Q, TextField
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.translation import get_language, gettext

from compliance.models import (
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
    SCFCatalogTranslationStatus,
    SCFControl,
    SCFDomain,
    SCFReferenceEdition,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.scf_versioning import (
    control_translation_hash,
    domain_translation_hash,
    objective_statement_hash,
    parse_scf_version,
    reference_entry_translation_hash,
)
from compliance.services.scf_loader import active_reference_edition, active_scf_release
from core.models import AuditEvent, lock_task_graph

SOURCE_LANGUAGE = "en"
MAX_BULK_UPDATE_ITEMS = 50

ENTITY_FIELD_SCHEMAS: dict[str, dict[str, type]] = {
    SCFCatalogTranslationKind.DOMAIN: {"name": str},
    SCFCatalogTranslationKind.CONTROL: {
        "title": str,
        "description": str,
        "question": str,
        "maturity_criteria": dict,
        "solutions": dict,
    },
    SCFCatalogTranslationKind.OBJECTIVE: {"statement": str},
    SCFCatalogTranslationKind.RISK: {"grouping": str, "title": str, "description": str},
    SCFCatalogTranslationKind.THREAT: {"grouping": str, "title": str, "description": str},
}

REQUIRED_NON_EMPTY_FIELDS: dict[str, tuple[str, ...]] = {
    SCFCatalogTranslationKind.DOMAIN: ("name",),
    SCFCatalogTranslationKind.CONTROL: ("title", "description"),
    SCFCatalogTranslationKind.OBJECTIVE: ("statement",),
    SCFCatalogTranslationKind.RISK: ("title",),
    SCFCatalogTranslationKind.THREAT: ("title",),
}


def normalize_language_code(language: str | None) -> str:
    return str(language or "").strip().lower().replace("_", "-")


def translatable_languages() -> list[tuple[str, str]]:
    """Return configured system languages eligible for local SCF translations (excluding 'en')."""
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for code, label in getattr(settings, "LANGUAGES", ()):
        normalized = normalize_language_code(code)
        if not normalized or normalized == SOURCE_LANGUAGE or normalized in seen:
            continue
        seen.add(normalized)
        result.append((normalized, str(label)))
    return result


def validate_target_language(language: str | None) -> str:
    normalized = normalize_language_code(language)
    valid = {code for code, _ in translatable_languages()}
    if not normalized or normalized == SOURCE_LANGUAGE or normalized not in valid:
        allowed = ", ".join(sorted(valid))
        raise ValidationError(
            {
                "language": gettext("Select a valid non-English system language ({allowed}).").format(
                    allowed=allowed
                )
            }
        )
    return normalized


def active_translation_language(language: str | None = None) -> str | None:
    """Resolve the active language to a configured non-English translation code, or None for English."""
    raw = normalize_language_code(language if language is not None else get_language())
    if not raw or raw == SOURCE_LANGUAGE:
        return None
    valid = [code for code, _ in translatable_languages()]
    if raw in valid:
        return raw
    base = raw.split("-", 1)[0]
    if base == SOURCE_LANGUAGE:
        return None
    for candidate in valid:
        if candidate == base or candidate.startswith(f"{base}-"):
            return candidate
    return None


def object_translation_hash(obj) -> str:
    """Return the canonical translation content hash for an SCF catalog ORM object."""
    if isinstance(obj, SCFAssessmentObjective):
        return obj.statement_hash or objective_statement_hash(obj.statement)
    existing = getattr(obj, "translation_hash", "")
    if existing:
        return existing
    if isinstance(obj, SCFDomain):
        return domain_translation_hash(obj.name)
    if isinstance(obj, SCFControl):
        return control_translation_hash(
            title=obj.title,
            description=obj.description,
            question=obj.question,
            maturity_criteria=obj.maturity_criteria,
            solutions=obj.solutions,
        )
    if isinstance(obj, (SCFRiskCatalogEntry, SCFThreatCatalogEntry)):
        return reference_entry_translation_hash(
            grouping=obj.grouping,
            title=obj.title,
            description=obj.description,
        )
    raise TypeError(f"Unsupported SCF catalog object for translation: {type(obj)!r}")


def extract_source_payload(obj) -> tuple[str, str, dict, str, str]:
    """Return ``(entity_kind, content_hash, source_fields, reference_code, domain_code)``."""
    if isinstance(obj, SCFDomain):
        return (
            SCFCatalogTranslationKind.DOMAIN,
            object_translation_hash(obj),
            {"name": obj.name},
            obj.code,
            obj.code,
        )
    if isinstance(obj, SCFControl):
        domain_code = obj.domain.code if getattr(obj, "domain_id", None) else obj.code.split("-", 1)[0]
        return (
            SCFCatalogTranslationKind.CONTROL,
            object_translation_hash(obj),
            {
                "title": obj.title,
                "description": obj.description,
                "question": obj.question,
                "maturity_criteria": {str(k): str(v) for k, v in (obj.maturity_criteria or {}).items()},
                "solutions": {str(k): str(v) for k, v in (obj.solutions or {}).items()},
            },
            obj.code,
            domain_code,
        )
    if isinstance(obj, SCFAssessmentObjective):
        control_code = obj.control.code if getattr(obj, "control_id", None) else obj.code.split(".", 1)[0]
        domain_code = control_code.split("-", 1)[0]
        return (
            SCFCatalogTranslationKind.OBJECTIVE,
            object_translation_hash(obj),
            {"statement": obj.statement},
            obj.code,
            domain_code,
        )
    if isinstance(obj, SCFRiskCatalogEntry):
        return (
            SCFCatalogTranslationKind.RISK,
            object_translation_hash(obj),
            {"grouping": obj.grouping, "title": obj.title, "description": obj.description},
            obj.code,
            "",
        )
    if isinstance(obj, SCFThreatCatalogEntry):
        return (
            SCFCatalogTranslationKind.THREAT,
            object_translation_hash(obj),
            {"grouping": obj.grouping, "title": obj.title, "description": obj.description},
            obj.code,
            "",
        )
    raise TypeError(f"Unsupported SCF catalog object: {type(obj)!r}")


def validate_and_merge_translated_fields(
    entity_kind: str,
    source_fields: dict,
    current_translated: dict,
    patch_fields: dict,
) -> dict:
    """Validate structure and merge partial or complete edits into ``translated_fields``."""
    if not isinstance(patch_fields, dict):
        raise ValidationError({"translated_fields": gettext("Translated fields must be a JSON object.")})
    schema = ENTITY_FIELD_SCHEMAS.get(entity_kind)
    if schema is None:
        raise ValidationError({"entity_kind": gettext("Unsupported catalog entity type.")})

    unknown_keys = sorted(set(patch_fields) - set(schema))
    if unknown_keys:
        raise ValidationError(
            {
                "translated_fields": gettext("Unexpected fields for {kind}: {fields}.").format(
                    kind=entity_kind, fields=", ".join(unknown_keys)
                )
            }
        )

    merged = copy.deepcopy(current_translated or source_fields or {})
    for key, expected_type in schema.items():
        if key not in merged:
            merged[key] = copy.deepcopy(source_fields.get(key, {} if expected_type is dict else ""))

    errors: dict[str, str] = {}
    for key, value in patch_fields.items():
        expected_type = schema[key]
        if expected_type is str:
            if not isinstance(value, str):
                errors[key] = gettext("Expected a text value.")
                continue
            if (
                key in REQUIRED_NON_EMPTY_FIELDS.get(entity_kind, ())
                and str(source_fields.get(key, "")).strip()
                and not value.strip()
            ):
                errors[key] = gettext("This field cannot be blank.")
                continue
            merged[key] = value
        elif expected_type is dict:
            if not isinstance(value, dict):
                errors[key] = gettext("Expected an object mapping keys to text values.")
                continue
            allowed_subkeys = set((source_fields.get(key) or {}).keys())
            extra_subkeys = sorted(set(str(k) for k in value.keys()) - allowed_subkeys)
            if extra_subkeys:
                errors[key] = gettext("Unexpected keys in {field}: {keys}.").format(
                    field=key, keys=", ".join(extra_subkeys)
                )
                continue
            current_map = dict(merged.get(key) or {})
            for subkey, subvalue in value.items():
                if not isinstance(subvalue, str):
                    errors[key] = gettext("All values inside {field} must be strings.").format(field=key)
                    break
                current_map[str(subkey)] = subvalue
            merged[key] = current_map

    if errors:
        raise ValidationError({"translated_fields": [f"{k}: {v}" for k, v in errors.items()]})
    return merged


def _resolve_target_editions(
    edition: str | None = None,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[SCFCatalogRelease | None, SCFReferenceEdition | None, str]:
    if edition:
        release = (
            SCFCatalogRelease.objects.using(using)
            .filter(version=edition)
            .order_by("-is_builtin", "-created_at")
            .first()
        )
        ref_edition = SCFReferenceEdition.objects.using(using).filter(version=edition).first()
        if release is None and ref_edition is None:
            raise ValidationError(
                {"edition": gettext("SCF edition {version} is not installed.").format(version=edition)}
            )
        return release, ref_edition, edition
    release = active_scf_release(using=using)
    ref_edition = (
        SCFReferenceEdition.objects.using(using).filter(version=release.version).first()
        if release is not None
        else None
    )
    if ref_edition is None:
        ref_edition = active_reference_edition(using=using)
    version = (
        release.version if release is not None else (ref_edition.version if ref_edition is not None else "")
    )
    return release, ref_edition, version


def initialize_language_translations(
    language: str,
    *,
    edition: str | None = None,
    actor=None,
    source: str = "SYSTEM",
    record_audit: bool = True,
    using: str = DEFAULT_DB_ALIAS,
) -> dict:
    """Idempotently seed original English catalog texts for a target language.

    Existing TRANSLATED rows with the same (entity_kind, content_hash, language) are never
    overwritten; only metadata (latest_edition, reference_code, domain_code) is refreshed.
    """
    target_lang = validate_target_language(language)
    release, ref_edition, edition_version = _resolve_target_editions(edition, using=using)

    candidates: dict[tuple[str, str], tuple[dict, str, str]] = {}

    if release is not None:
        for domain in SCFDomain.objects.using(using).filter(release=release).order_by("sort_order", "code"):
            kind, content_hash, fields, ref_code, domain_code = extract_source_payload(domain)
            candidates.setdefault((kind, content_hash), (fields, ref_code, domain_code))

        controls = list(
            SCFControl.objects.using(using)
            .filter(release=release)
            .select_related("domain")
            .order_by("source_order", "code")
        )
        for control in controls:
            kind, content_hash, fields, ref_code, domain_code = extract_source_payload(control)
            candidates.setdefault((kind, content_hash), (fields, ref_code, domain_code))

        objectives = (
            SCFAssessmentObjective.objects.using(using)
            .filter(control__release=release)
            .select_related("control")
            .order_by("control__source_order", "source_row", "code")
        )
        for objective in objectives:
            kind, content_hash, fields, ref_code, domain_code = extract_source_payload(objective)
            candidates.setdefault((kind, content_hash), (fields, ref_code, domain_code))

    if ref_edition is not None:
        for risk in (
            SCFRiskCatalogEntry.objects.using(using)
            .filter(edition=ref_edition)
            .order_by("source_order", "code")
        ):
            kind, content_hash, fields, ref_code, domain_code = extract_source_payload(risk)
            candidates.setdefault((kind, content_hash), (fields, ref_code, domain_code))

        for threat in (
            SCFThreatCatalogEntry.objects.using(using)
            .filter(edition=ref_edition)
            .order_by("source_order", "code")
        ):
            kind, content_hash, fields, ref_code, domain_code = extract_source_payload(threat)
            candidates.setdefault((kind, content_hash), (fields, ref_code, domain_code))

    with transaction.atomic(using=using):
        if record_audit and using == DEFAULT_DB_ALIAS:
            lock_task_graph(using=using)
        existing_rows = {
            (row.entity_kind, row.content_hash): row
            for row in SCFCatalogTranslation.objects.using(using).filter(language=target_lang)
        }
        to_create: list[SCFCatalogTranslation] = []
        to_refresh: list[SCFCatalogTranslation] = []
        preserved_translated = 0
        preserved_original = 0
        target_semver = parse_scf_version(edition_version)

        for (kind, content_hash), (fields, ref_code, domain_code) in candidates.items():
            existing = existing_rows.get((kind, content_hash))
            if existing is None:
                to_create.append(
                    SCFCatalogTranslation(
                        entity_kind=kind,
                        content_hash=content_hash,
                        language=target_lang,
                        status=SCFCatalogTranslationStatus.ORIGINAL,
                        reference_code=ref_code,
                        domain_code=domain_code,
                        latest_edition=edition_version,
                        source_fields=fields,
                        translated_fields=copy.deepcopy(fields),
                    )
                )
                continue

            if existing.status == SCFCatalogTranslationStatus.TRANSLATED:
                preserved_translated += 1
            else:
                preserved_original += 1

            existing_semver = parse_scf_version(existing.latest_edition)
            should_update_meta = not existing.latest_edition or target_semver >= existing_semver
            if should_update_meta and (
                existing.latest_edition != edition_version
                or existing.reference_code != ref_code
                or existing.domain_code != domain_code
            ):
                existing.latest_edition = edition_version
                existing.reference_code = ref_code
                existing.domain_code = domain_code
                to_refresh.append(existing)

        if to_create:
            SCFCatalogTranslation.objects.using(using).bulk_create(
                to_create, batch_size=1000, ignore_conflicts=True
            )
        if to_refresh:
            SCFCatalogTranslation.objects.using(using).bulk_update(
                to_refresh, ["latest_edition", "reference_code", "domain_code"], batch_size=1000
            )

        if (
            record_audit
            and using == DEFAULT_DB_ALIAS
            and "core_auditevent" in connections[using].introspection.table_names()
        ):
            AuditEvent.append(
                action="SCF_CATALOG_TRANSLATIONS_INITIALIZED",
                object_type="compliance.scfcatalogtranslation",
                object_id=target_lang,
                actor=actor,
                source=source,
                after={
                    "language": target_lang,
                    "edition": edition_version,
                    "created": len(to_create),
                    "preserved_translated": preserved_translated,
                    "preserved_original": preserved_original,
                },
            )

    return {
        "language": target_lang,
        "edition": edition_version,
        "created": len(to_create),
        "refreshed": len(to_refresh),
        "preserved_translated": preserved_translated,
        "preserved_original": preserved_original,
        "total": len(candidates),
    }


def sync_initialized_languages_for_edition(
    edition_version: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, dict]:
    """Automatically seed new/changed entries for languages already initialized in this instance."""
    if "compliance_scfcatalogtranslation" not in connections[using].introspection.table_names():
        return {}
    valid = {code for code, _ in translatable_languages()}
    languages = [
        lang
        for lang in SCFCatalogTranslation.objects.using(using)
        .order_by()
        .values_list("language", flat=True)
        .distinct()
        if lang in valid
    ]
    results: dict[str, dict] = {}
    for lang in languages:
        results[lang] = initialize_language_translations(
            lang,
            edition=edition_version,
            record_audit=False,
            using=using,
        )
    return results


def ensure_translation_entry_for_object(
    obj,
    language: str,
    *,
    edition: str | None = None,
) -> SCFCatalogTranslation:
    """Get or create a single translation record initialized with the object's original English text."""
    target_lang = validate_target_language(language)
    kind, content_hash, fields, ref_code, domain_code = extract_source_payload(obj)
    edition_version = edition or ""
    if not edition_version:
        if hasattr(obj, "release") and obj.release_id:
            edition_version = obj.release.version
        elif hasattr(obj, "control") and obj.control_id:
            edition_version = obj.control.release.version
        elif hasattr(obj, "edition") and obj.edition_id:
            edition_version = obj.edition.version
    entry, _ = SCFCatalogTranslation.objects.get_or_create(
        entity_kind=kind,
        content_hash=content_hash,
        language=target_lang,
        defaults={
            "status": SCFCatalogTranslationStatus.ORIGINAL,
            "reference_code": ref_code,
            "domain_code": domain_code,
            "latest_edition": edition_version,
            "source_fields": fields,
            "translated_fields": copy.deepcopy(fields),
        },
    )
    return entry


@transaction.atomic
def update_translation(
    entry: SCFCatalogTranslation,
    *,
    translated_fields: dict | None = None,
    status: str | None = None,
    actor=None,
    source: str = "WEB",
    record_audit: bool = True,
) -> SCFCatalogTranslation:
    """Update a single translation entry, preserving schema invariants and audit trail."""
    if record_audit:
        lock_task_graph()
    entry.refresh_from_db(from_queryset=SCFCatalogTranslation.objects.select_for_update())
    before_status = entry.status
    if status is not None and status not in SCFCatalogTranslationStatus.values:
        raise ValidationError({"status": gettext("Invalid translation status.")})

    if status == SCFCatalogTranslationStatus.ORIGINAL and translated_fields is None:
        return reset_translation(entry, actor=actor, source=source, record_audit=record_audit)

    merged = (
        validate_and_merge_translated_fields(
            entry.entity_kind,
            entry.source_fields,
            entry.translated_fields,
            translated_fields,
        )
        if translated_fields is not None
        else copy.deepcopy(entry.translated_fields or entry.source_fields)
    )

    if status is not None:
        next_status = status
    elif merged != entry.source_fields:
        next_status = SCFCatalogTranslationStatus.TRANSLATED
    else:
        next_status = entry.status

    entry.translated_fields = merged
    entry.status = next_status
    entry.updated_by = actor if getattr(actor, "is_authenticated", False) else None
    entry.translated_at = timezone.now() if next_status == SCFCatalogTranslationStatus.TRANSLATED else None
    entry.save(update_fields=["translated_fields", "status", "updated_by", "translated_at", "updated_at"])

    if record_audit:
        AuditEvent.append(
            action="SCF_CATALOG_TRANSLATION_UPDATED",
            object_type="compliance.scfcatalogtranslation",
            object_id=str(entry.pk),
            actor=actor,
            source=source,
            before={"status": before_status},
            after={
                "language": entry.language,
                "entity_kind": entry.entity_kind,
                "reference_code": entry.reference_code,
                "status": entry.status,
            },
        )
    return entry


@transaction.atomic
def reset_translation(
    entry: SCFCatalogTranslation,
    *,
    actor=None,
    source: str = "WEB",
    record_audit: bool = True,
) -> SCFCatalogTranslation:
    """Restore an entry back to its original English text with status=ORIGINAL."""
    if record_audit:
        lock_task_graph()
    entry.refresh_from_db(from_queryset=SCFCatalogTranslation.objects.select_for_update())
    before_status = entry.status
    entry.translated_fields = copy.deepcopy(entry.source_fields)
    entry.status = SCFCatalogTranslationStatus.ORIGINAL
    entry.updated_by = actor if getattr(actor, "is_authenticated", False) else None
    entry.translated_at = None
    entry.save(update_fields=["translated_fields", "status", "updated_by", "translated_at", "updated_at"])
    if record_audit:
        AuditEvent.append(
            action="SCF_CATALOG_TRANSLATION_UPDATED",
            object_type="compliance.scfcatalogtranslation",
            object_id=str(entry.pk),
            actor=actor,
            source=source,
            before={"status": before_status},
            after={
                "language": entry.language,
                "entity_kind": entry.entity_kind,
                "reference_code": entry.reference_code,
                "status": entry.status,
                "reset": True,
            },
        )
    return entry


@transaction.atomic
def bulk_update_translations(
    items: list[dict],
    *,
    actor=None,
    source: str = "API",
    max_items: int = MAX_BULK_UPDATE_ITEMS,
) -> dict:
    """Atomically update up to ``max_items`` translation entries (ideal for MCP and scripts)."""
    if not isinstance(items, list) or not items:
        raise ValidationError({"items": gettext("Provide a non-empty list of translation updates.")})
    if len(items) > max_items:
        raise ValidationError(
            {
                "items": gettext("At most {limit} translations can be updated per request.").format(
                    limit=max_items
                )
            }
        )

    ids = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not item.get("id"):
            raise ValidationError({"items": [f"[{index}] {gettext('Each item must include an id.')}"]})
        try:
            normalized_id = str(UUID(str(item["id"]).strip()))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValidationError({"items": [f"[{index}] {gettext('Invalid translation id.')}"]}) from exc
        ids.append(normalized_id)

    lock_task_graph()
    entries = {
        str(entry.pk): entry
        for entry in SCFCatalogTranslation.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    }
    missing = [item_id for item_id in ids if item_id not in entries]
    if missing:
        raise ValidationError(
            {"items": gettext("Unknown translation id(s): {ids}.").format(ids=", ".join(missing))}
        )

    updated_ids: list[str] = []
    languages: set[str] = set()
    for index, item in enumerate(items):
        entry = entries[ids[index]]
        try:
            update_translation(
                entry,
                translated_fields=item.get("translated_fields"),
                status=item.get("status"),
                actor=actor,
                source=source,
                record_audit=False,
            )
        except ValidationError as exc:
            detail = "; ".join(exc.messages)
            raise ValidationError({"items": [f"[{index}] {detail}"]}) from exc
        updated_ids.append(str(entry.pk))
        languages.add(entry.language)

    AuditEvent.append(
        action="SCF_CATALOG_TRANSLATIONS_BULK_UPDATED",
        object_type="compliance.scfcatalogtranslation",
        object_id=",".join(sorted(languages)),
        actor=actor,
        source=source,
        after={
            "count": len(updated_ids),
            "languages": sorted(languages),
            "sample_ids": updated_ids[:10],
        },
    )
    return {"updated": len(updated_ids), "ids": updated_ids}


def previous_translation_hint(entry: SCFCatalogTranslation) -> SCFCatalogTranslation | None:
    """Return a prior TRANSLATED entry with the same code to help translate updated SCF versions."""
    if entry.status != SCFCatalogTranslationStatus.ORIGINAL or not entry.reference_code:
        return None
    return (
        SCFCatalogTranslation.objects.filter(
            language=entry.language,
            entity_kind=entry.entity_kind,
            reference_code=entry.reference_code,
            status=SCFCatalogTranslationStatus.TRANSLATED,
        )
        .exclude(pk=entry.pk)
        .order_by("-translated_at", "-updated_at")
        .first()
    )


def filter_translations_for_edition(
    queryset,
    edition: str | None,
    *,
    using: str = DEFAULT_DB_ALIAS,
):
    """Filter translations belonging to an SCF edition, including unchanged hashes reused by newer editions."""
    cleaned = str(edition or "").strip()
    if not cleaned or cleaned == "all":
        return queryset

    release = (
        SCFCatalogRelease.objects.using(using)
        .filter(version=cleaned)
        .order_by("-is_builtin", "-created_at")
        .first()
    )
    ref_edition = SCFReferenceEdition.objects.using(using).filter(version=cleaned).first()
    if release is None and ref_edition is None:
        return queryset.filter(latest_edition=cleaned)

    edition_q = Q()
    if release is not None:
        edition_q |= Q(
            entity_kind=SCFCatalogTranslationKind.DOMAIN,
            content_hash__in=SCFDomain.objects.using(using)
            .filter(release=release)
            .values("translation_hash"),
        )
        edition_q |= Q(
            entity_kind=SCFCatalogTranslationKind.CONTROL,
            content_hash__in=SCFControl.objects.using(using)
            .filter(release=release)
            .values("translation_hash"),
        )
        edition_q |= Q(
            entity_kind=SCFCatalogTranslationKind.OBJECTIVE,
            content_hash__in=SCFAssessmentObjective.objects.using(using)
            .filter(control__release=release)
            .values("statement_hash"),
        )
    if ref_edition is not None:
        edition_q |= Q(
            entity_kind=SCFCatalogTranslationKind.RISK,
            content_hash__in=SCFRiskCatalogEntry.objects.using(using)
            .filter(edition=ref_edition)
            .values("translation_hash"),
        )
        edition_q |= Q(
            entity_kind=SCFCatalogTranslationKind.THREAT,
            content_hash__in=SCFThreatCatalogEntry.objects.using(using)
            .filter(edition=ref_edition)
            .values("translation_hash"),
        )
    return queryset.filter(edition_q)


def translation_summary(
    *,
    language: str | None = None,
    edition: str | None = None,
) -> list[dict]:
    """Return translation coverage stats grouped by language and entity kind."""
    qs = SCFCatalogTranslation.objects.all()
    if language:
        qs = qs.filter(language=normalize_language_code(language))
    if edition:
        qs = filter_translations_for_edition(qs, edition)

    rows = qs.values("language", "entity_kind").annotate(
        total=Count("id"),
        translated=Count("id", filter=Q(status=SCFCatalogTranslationStatus.TRANSLATED)),
        original=Count("id", filter=Q(status=SCFCatalogTranslationStatus.ORIGINAL)),
    )
    grouped: dict[str, dict] = {}
    labels = dict(translatable_languages())
    for row in rows:
        lang = row["language"]
        bucket = grouped.setdefault(
            lang,
            {
                "language": lang,
                "label": labels.get(lang, lang),
                "total": 0,
                "translated": 0,
                "original": 0,
                "percent": 0.0,
                "by_kind": {},
            },
        )
        bucket["total"] += row["total"]
        bucket["translated"] += row["translated"]
        bucket["original"] += row["original"]
        bucket["by_kind"][row["entity_kind"]] = {
            "total": row["total"],
            "translated": row["translated"],
            "original": row["original"],
        }

    if language:
        norm = normalize_language_code(language)
        if norm not in grouped and norm in labels:
            grouped[norm] = {
                "language": norm,
                "label": labels[norm],
                "total": 0,
                "translated": 0,
                "original": 0,
                "percent": 0.0,
                "by_kind": {},
            }

    for bucket in grouped.values():
        total = bucket["total"]
        bucket["percent"] = round((bucket["translated"] / total) * 100.0, 1) if total else 0.0
    return [grouped[key] for key in sorted(grouped)]


def attach_translations(
    objects: Iterable,
    entity_kind: str,
    *,
    language: str | None = None,
) -> list:
    """Attach translated field maps to ORM objects in one SQL query without mutating model fields."""
    items = [obj for obj in objects if obj is not None]
    if not items:
        return items
    lang = active_translation_language(language)
    if not lang:
        for obj in items:
            obj._scf_translated = None
            obj._scf_translation_lang = SOURCE_LANGUAGE
        return items

    hashes = {object_translation_hash(obj) for obj in items}
    rows = SCFCatalogTranslation.objects.filter(
        language=lang,
        entity_kind=entity_kind,
        status=SCFCatalogTranslationStatus.TRANSLATED,
        content_hash__in=hashes,
    ).values_list("content_hash", "translated_fields")
    mapping = dict(rows)

    for obj in items:
        translated = mapping.get(object_translation_hash(obj))
        obj._scf_translated = translated
        obj._scf_translation_lang = lang if translated else SOURCE_LANGUAGE
    return items


def attach_control_translations(
    controls: Iterable[SCFControl],
    *,
    language: str | None = None,
    include_domains: bool = True,
    include_objectives: bool = False,
) -> list[SCFControl]:
    """Batch-attach translations to controls and optionally their prefetched domains and AOs."""
    items = [control for control in controls if control is not None]
    if not items:
        return items
    attach_translations(items, SCFCatalogTranslationKind.CONTROL, language=language)
    if include_domains:
        domains = []
        seen_domain_ids = set()
        for control in items:
            if "domain" in control._state.fields_cache:
                domain = control.domain
                if domain is not None and domain.pk not in seen_domain_ids:
                    seen_domain_ids.add(domain.pk)
                    domains.append(domain)
        if domains:
            attach_translations(domains, SCFCatalogTranslationKind.DOMAIN, language=language)
    if include_objectives:
        objectives = []
        for control in items:
            prefetched = getattr(control, "_prefetched_objects_cache", {})
            if "assessment_objectives" in prefetched:
                objectives.extend(prefetched["assessment_objectives"])
        if objectives:
            attach_translations(objectives, SCFCatalogTranslationKind.OBJECTIVE, language=language)
    return items


def attach_snapshot_objective_translations(
    objectives: Iterable[dict],
    *,
    language: str | None = None,
) -> list[dict]:
    """Return shallow copies of snapshot objective dicts decorated with active-language translations."""
    copies = [dict(obj) for obj in objectives if isinstance(obj, dict)]
    if not copies:
        return copies
    lang = active_translation_language(language)
    if not lang:
        for obj in copies:
            obj["_scf_translated"] = None
            obj["_scf_translation_lang"] = SOURCE_LANGUAGE
        return copies

    hashes = {objective_statement_hash(obj.get("statement", "")) for obj in copies}
    mapping = dict(
        SCFCatalogTranslation.objects.filter(
            language=lang,
            entity_kind=SCFCatalogTranslationKind.OBJECTIVE,
            status=SCFCatalogTranslationStatus.TRANSLATED,
            content_hash__in=hashes,
        ).values_list("content_hash", "translated_fields")
    )
    for obj in copies:
        translated = mapping.get(objective_statement_hash(obj.get("statement", "")))
        obj["_scf_translated"] = translated
        obj["_scf_translation_lang"] = lang if translated else SOURCE_LANGUAGE
    return copies


def resolve_field(obj, field_name: str):
    """Return the translated field value attached to ``obj``, falling back seamlessly to English."""
    if obj is None:
        return ""
    if isinstance(obj, dict):
        original = obj.get(field_name, "")
        translated = obj.get("_scf_translated")
    else:
        original = getattr(obj, field_name, "")
        translated = getattr(obj, "_scf_translated", None)
    if not translated or field_name not in translated:
        return original
    value = translated.get(field_name)
    if isinstance(original, dict):
        if not isinstance(value, dict):
            return original
        return {k: (value.get(k) or orig_v) for k, orig_v in original.items()}
    if isinstance(value, str) and value.strip():
        return value
    return original


def resolve_lang(obj) -> str:
    """Return the effective BCP-47 language code of the displayed text on ``obj``."""
    if isinstance(obj, dict):
        return obj.get("_scf_translation_lang") or SOURCE_LANGUAGE
    return getattr(obj, "_scf_translation_lang", SOURCE_LANGUAGE) or SOURCE_LANGUAGE


def is_translated(obj) -> bool:
    if isinstance(obj, dict):
        return bool(obj.get("_scf_translated"))
    return bool(getattr(obj, "_scf_translated", None))


def json_text_search_q(annotation_name: str, query: str) -> Q:
    """Build a DB-portable Q filter matching plain Unicode (PostgreSQL jsonb) and \\uXXXX-escaped JSON (SQLite)."""
    cleaned = str(query or "").strip()
    if not cleaned:
        return Q()
    variants = {
        cleaned,
        cleaned.lower(),
        cleaned.title(),
        json.dumps(cleaned)[1:-1],
        json.dumps(cleaned.lower())[1:-1],
        json.dumps(cleaned.title())[1:-1],
    }
    combined = Q()
    for variant in variants:
        if variant:
            combined |= Q(**{f"{annotation_name}__icontains": variant})
    return combined


def matching_translated_hashes(
    entity_kind: str,
    query: str,
    *,
    language: str | None = None,
) -> list[str]:
    """Return content hashes whose translated text matches ``query`` in the active language."""
    lang = active_translation_language(language)
    cleaned = str(query or "").strip()
    if not lang or not cleaned:
        return []
    return list(
        SCFCatalogTranslation.objects.filter(
            language=lang,
            entity_kind=entity_kind,
            status=SCFCatalogTranslationStatus.TRANSLATED,
        )
        .annotate(_translated_text=Cast("translated_fields", output_field=TextField()))
        .filter(json_text_search_q("_translated_text", cleaned))
        .values_list("content_hash", flat=True)
    )
