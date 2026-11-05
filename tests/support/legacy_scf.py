"""Construct historical upload records in disposable tests; never installed as application code."""

import hashlib
from collections import OrderedDict, defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from compliance.models import (
    CatalogImportStatus,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceSource,
    SCFRiskReference,
    SCFThreatReference,
)
from compliance.services.catalog import MAX_CATALOG_SIZE, CatalogParseError, ParsedCatalog, parse_scf_csv
from core.models import AuditEvent


def catalog_diff(parsed: ParsedCatalog) -> dict[str, int | str]:
    current = SCFCatalogRelease.objects.order_by("-created_at").first()
    if not current:
        return {
            "from_version": "",
            "controls_added": len(parsed.controls),
            "controls_changed": 0,
            "controls_removed": 0,
            "sources_added": len(parsed.sources),
            "sources_removed": 0,
            "mappings_added": sum(
                len(values) for item in parsed.controls for values in item.mappings.values()
            ),
            "mappings_removed": 0,
        }
    existing_controls = dict(current.controls.values_list("code", "content_hash"))
    parsed_controls = {item.code: item.content_hash for item in parsed.controls}
    existing_sources = set(current.reference_sources.values_list("key", flat=True))
    parsed_sources = {item.key for item in parsed.sources}
    existing_mappings = set(
        SCFControlReferenceMapping.objects.filter(control__release=current).values_list(
            "control__code", "reference__source__key", "reference__reference"
        )
    )
    parsed_mappings = {
        (item.code, source_key, reference)
        for item in parsed.controls
        for source_key, references in item.mappings.items()
        for reference in references
    }
    return {
        "from_version": current.version,
        "controls_added": len(set(parsed_controls) - set(existing_controls)),
        "controls_changed": sum(
            existing_controls.get(code) != digest
            for code, digest in parsed_controls.items()
            if code in existing_controls
        ),
        "controls_removed": len(set(existing_controls) - set(parsed_controls)),
        "sources_added": len(parsed_sources - existing_sources),
        "sources_removed": len(existing_sources - parsed_sources),
        "mappings_added": len(parsed_mappings - existing_mappings),
        "mappings_removed": len(existing_mappings - parsed_mappings),
    }


@transaction.atomic
def create_catalog_import(content: bytes, filename: str, user) -> SCFCatalogImport:
    if not content:
        raise ValidationError(gettext("SCF's CSV is empty."))
    if len(content) > MAX_CATALOG_SIZE:
        raise ValidationError(gettext("The SCF CSV exceeds the 20 MiB limit."))
    digest = hashlib.sha256(content).hexdigest()
    if (
        SCFCatalogImport.objects.filter(source_hash=digest).exists()
        or SCFCatalogRelease.objects.filter(source_hash=digest).exists()
    ):
        raise ValidationError(gettext("This SCF file has already been sent before."))
    return SCFCatalogImport.objects.create(
        original_name=filename[:255],
        source_hash=digest,
        source_content=content,
        uploaded_by=user,
    )


@transaction.atomic
def stage_catalog_import(batch: SCFCatalogImport) -> SCFCatalogImport:
    batch = SCFCatalogImport.objects.select_for_update(of=("self",)).get(pk=batch.pk)
    if batch.status == CatalogImportStatus.VALIDATED:
        return batch
    if batch.status != CatalogImportStatus.UPLOADED or not batch.source_content:
        raise ValidationError(gettext("Import does not have a CSV pending for validation."))
    content = bytes(batch.source_content)
    batch.status = CatalogImportStatus.VALIDATING
    batch.save(update_fields=["status", "updated_at"])
    try:
        parsed = parse_scf_csv(content)
        if SCFCatalogRelease.objects.filter(version=parsed.version).exists():
            raise CatalogParseError(
                gettext("The SCF {value0} version has already been imported.").format(
                    value0=f"{parsed.version}"
                )
            )
        diff = catalog_diff(parsed)
    except ValidationError as exc:
        batch.status = CatalogImportStatus.FAILED
        batch.error = "; ".join(exc.messages)
        batch.source_content = None
        batch.save(update_fields=["status", "error", "source_content", "updated_at"])
        return batch
    batch.status = CatalogImportStatus.VALIDATED
    batch.detected_version = parsed.version
    batch.summary = parsed.summary
    batch.diff = diff
    batch.warnings = parsed.warnings
    batch.error = ""
    batch.save(
        update_fields=[
            "status",
            "detected_version",
            "summary",
            "diff",
            "warnings",
            "error",
            "updated_at",
        ]
    )
    return batch


def _bulk_create_catalog(parsed: ParsedCatalog, batch: SCFCatalogImport) -> SCFCatalogRelease:
    release = SCFCatalogRelease.objects.create(
        version=parsed.version,
        source_hash=batch.source_hash,
        source_name=batch.original_name,
        imported_by=batch.uploaded_by,
        summary=parsed.summary,
    )
    domain_order: OrderedDict[str, str] = OrderedDict()
    for item in parsed.controls:
        domain_order.setdefault(item.domain_code, item.domain_name)
    domains = [
        SCFDomain(release=release, code=code, name=name, sort_order=index)
        for index, (code, name) in enumerate(domain_order.items())
    ]
    SCFDomain.objects.bulk_create(domains, batch_size=500)
    domains_by_code = {item.code: item for item in domains}
    controls = [
        SCFControl(
            release=release,
            domain=domains_by_code[item.domain_code],
            code=item.code,
            source_domain_name=item.domain_name,
            title=item.title,
            description=item.description,
            cadence=item.cadence,
            source_cadence=item.source_cadence,
            question=item.question,
            weight=item.weight,
            pptdf=item.pptdf,
            nist_function=item.nist_function,
            scrm_tiers=item.scrm_tiers,
            solutions=item.solutions,
            maturity_criteria=item.maturity_criteria,
            community_reference=item.community_reference,
            errata=item.errata,
            deprecated=item.deprecated,
            content_hash=item.content_hash,
            source_order=item.source_order,
        )
        for item in parsed.controls
    ]
    SCFControl.objects.bulk_create(controls, batch_size=1000)
    controls_by_code = {item.code: item for item in controls}
    parsed_by_code = {item.code: item for item in parsed.controls}
    parent_updates = []
    for code, control in controls_by_code.items():
        parent_code = parsed_by_code[code].parent_code
        if parent_code:
            control.parent = controls_by_code[parent_code]
            parent_updates.append(control)
    if parent_updates:
        SCFControl.objects.bulk_update(parent_updates, ["parent"], batch_size=1000)

    mapping_counts: defaultdict[str, int] = defaultdict(int)
    for item in parsed.controls:
        for key, values in item.mappings.items():
            mapping_counts[key] += len(values)
    sources = [
        SCFReferenceSource(
            release=release,
            key=item.key,
            name=item.name,
            raw_header=item.raw_header,
            kind=item.kind,
            header_lines=item.header_lines,
            source_order=item.source_order,
            mapping_count=mapping_counts[item.key],
        )
        for item in parsed.sources
    ]
    SCFReferenceSource.objects.bulk_create(sources, batch_size=500)
    sources_by_key = {item.key: item for item in sources}
    reference_keys = {
        (source_key, reference)
        for item in parsed.controls
        for source_key, references in item.mappings.items()
        for reference in references
    }
    references = [
        SCFReference(source=sources_by_key[source_key], reference=reference)
        for source_key, reference in sorted(reference_keys)
    ]
    SCFReference.objects.bulk_create(references, batch_size=2000)
    references_by_key = {(item.source.key, item.reference): item for item in references}
    control_mappings = [
        SCFControlReferenceMapping(
            control=controls_by_code[item.code],
            reference=references_by_key[(source_key, reference)],
        )
        for item in parsed.controls
        for source_key, values in item.mappings.items()
        for reference in values
    ]
    SCFControlReferenceMapping.objects.bulk_create(control_mappings, batch_size=4000)

    erl_codes = sorted({code for item in parsed.controls for code in item.erl_codes})
    erl_items = [SCFEvidenceRequest(release=release, code=code) for code in erl_codes]
    SCFEvidenceRequest.objects.bulk_create(erl_items, batch_size=500)
    erl_by_code = {item.code: item for item in erl_items}
    erl_through = SCFEvidenceRequest.controls.through
    erl_links = [
        erl_through(scfevidencerequest_id=erl_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.erl_codes
    ]
    erl_through.objects.bulk_create(erl_links, batch_size=4000)

    risk_codes = sorted({code for item in parsed.controls for code in item.risk_codes})
    risks = [SCFRiskReference(release=release, code=code) for code in risk_codes]
    SCFRiskReference.objects.bulk_create(risks, batch_size=500)
    risks_by_code = {item.code: item for item in risks}
    risk_through = SCFRiskReference.controls.through
    risk_links = [
        risk_through(scfriskreference_id=risks_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.risk_codes
    ]
    risk_through.objects.bulk_create(risk_links, batch_size=4000)

    threat_codes = sorted({code for item in parsed.controls for code in item.threat_codes})
    threats = [SCFThreatReference(release=release, code=code) for code in threat_codes]
    SCFThreatReference.objects.bulk_create(threats, batch_size=500)
    threats_by_code = {item.code: item for item in threats}
    threat_through = SCFThreatReference.controls.through
    threat_links = [
        threat_through(
            scfthreatreference_id=threats_by_code[code].pk,
            scfcontrol_id=controls_by_code[item.code].pk,
        )
        for item in parsed.controls
        for code in item.threat_codes
    ]
    threat_through.objects.bulk_create(threat_links, batch_size=4000)
    return release


@transaction.atomic
def confirm_catalog_import(batch: SCFCatalogImport) -> SCFCatalogRelease:
    batch = (
        SCFCatalogImport.objects.select_for_update(of=("self",))
        .select_related("uploaded_by")
        .get(pk=batch.pk)
    )
    if batch.status == CatalogImportStatus.COMPLETED:
        return SCFCatalogRelease.objects.get(source_hash=batch.source_hash)
    if batch.status != CatalogImportStatus.VALIDATED or not batch.source_content:
        raise ValidationError(gettext("The import is not ready for confirmation."))
    parsed = parse_scf_csv(bytes(batch.source_content))
    if parsed.version != batch.detected_version:
        raise ValidationError(gettext("The CSV version changed after validation."))
    if SCFCatalogRelease.objects.filter(version=parsed.version).exists():
        raise ValidationError(
            gettext("The SCF {value0} version has already been imported.").format(value0=f"{parsed.version}")
        )
    batch.status = CatalogImportStatus.PROCESSING
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_at", "updated_at"])
    release = _bulk_create_catalog(parsed, batch)
    batch.status = CatalogImportStatus.COMPLETED
    batch.completed_at = timezone.now()
    batch.source_content = None
    batch.summary = release.summary
    batch.save(update_fields=["status", "completed_at", "source_content", "summary", "updated_at"])
    AuditEvent.append(
        action="SCF_CATALOG_IMPORTED",
        object_type="compliance.scfcatalogrelease",
        object_id=str(release.pk),
        actor=batch.uploaded_by,
        source="SYSTEM",
        after={
            "version": release.version,
            "source_hash": release.source_hash,
            "summary": release.summary,
        },
    )
    return release
