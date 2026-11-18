from __future__ import annotations

import csv
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from pypdf import PdfWriter

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ControlCadence,
    ControlTest,
    ExecutionMode,
    ReferenceSourceKind,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceSource,
)
from compliance.services.programs import (
    rebuild_baseline_controls,
)
from compliance.services.workflow import (
    add_assessment_test,
)
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import approve_test as approve_test
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures


def evidence_file(text: str = "Evidence") -> SimpleUploadedFile:
    """Evidence is always an attached file; distinct text keeps each file's hash distinct."""
    return SimpleUploadedFile("evidence.txt", text.encode(), content_type="text/plain")


def _passive_pdf_bytes() -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    return output.getvalue()


def synthetic_scf_csv(*, duplicate=False, bad_cadence=False, omit_columns=()) -> bytes:
    headers = [
        "SCF Domain",
        "SCF Control",
        "SCF #",
        "Secure Controls Framework (SCF) Control Description",
        "Conformity Validation Cadence",
        "Evidence Request List (ERL) #",
        "SCF Control Question",
        "Relative Control Weighting",
        "PPTDF Applicability",
        "NIST CSF Function Grouping",
        "Possible Solutions & Considerations - Micro-Small Business",
        "Possible Solutions & Considerations - Small Business",
        "Possible Solutions & Considerations - Medium Business",
        "Possible Solutions & Considerations - Large Business",
        "Possible Solutions & Considerations - Enterprise",
        "SCRM Focus - Tier 1 Strategic",
        "SCRM Focus - Tier 2 Operational",
        "SCRM Focus - Tier 3 Tactical",
        "SCR-CMM Level 0",
        "SCR-CMM Level 1",
        "SCR-CMM Level 2",
        "SCR-CMM Level 3",
        "SCR-CMM Level 4",
        "SCR-CMM Level 5",
        "SCF Community Derived",
        "SCF Profile Example",
        "ISO 27001\nInternational standard",
        "Minimum Security Requirements",
        "Risk Threat Summary",
        "Control Threat Summary",
        "Risk R-01",
        "Threat MT-01",
        "Errata 2026.2",
    ]

    def row(code, title, cadence="Annual"):
        values = {header: "" for header in headers}
        values.update(
            {
                "SCF Domain": "Governance",
                "SCF Control": title,
                "SCF #": code,
                "Secure Controls Framework (SCF) Control Description": "Literal\nmultiline description",
                "Conformity Validation Cadence": cadence,
                "Evidence Request List (ERL) #": "ERL-01",
                "SCF Control Question": "Is the control implemented?",
                "Relative Control Weighting": "5",
                "PPTDF Applicability": "People",
                "NIST CSF Function Grouping": "Govern",
                "Possible Solutions & Considerations - Micro-Small Business": "Micro solution",
                "Possible Solutions & Considerations - Small Business": "Small solution",
                "Possible Solutions & Considerations - Medium Business": "Medium solution",
                "Possible Solutions & Considerations - Large Business": "Large solution",
                "Possible Solutions & Considerations - Enterprise": "Enterprise solution",
                "SCRM Focus - Tier 1 Strategic": "x",
                "SCR-CMM Level 0": "Nonexistent",
                "SCR-CMM Level 1": "Initial",
                "SCR-CMM Level 2": "Repeatable",
                "SCR-CMM Level 3": "Defined",
                "SCR-CMM Level 4": "Measured",
                "SCR-CMM Level 5": "Optimized",
                "SCF Community Derived": "SCF-C",
                "SCF Profile Example": "P-01",
                "ISO 27001\nInternational standard": "A.5.1\nA.5.2",
                "Risk Threat Summary": "Risk R-01",
                "Control Threat Summary": "Threat MT-01",
                "Risk R-01": "x",
                "Threat MT-01": "x",
                "Errata 2026.2": "",
            }
        )
        return [values[header] for header in headers]

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    included_indexes = [index for index, header in enumerate(headers) if header not in omit_columns]
    for values in (
        headers,
        row("GOV-01", "Governance", "" if bad_cadence else "Annual"),
        row("GOV-01" if duplicate else "GOV-01.1", "Subcontrol", "Quarterly"),
    ):
        writer.writerow([values[index] for index in included_indexes])
    return ("\ufeff" + output.getvalue()).encode()


@pytest.fixture
def catalog_factory(user_factory):
    counter = 0

    def create(version="test", *, control_code="GOV-01"):
        nonlocal counter
        counter += 1
        importer = user_factory(role=None, username=f"importer{counter}")
        release = SCFCatalogRelease.objects.create(
            version=f"{version}-{counter}",
            source_hash=f"{counter:064x}",
            source_name="fixture.csv",
            imported_by=importer,
            summary={},
        )
        domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance", sort_order=1)
        control = SCFControl.objects.create(
            release=release,
            domain=domain,
            code=control_code,
            source_domain_name="Governance",
            title="Governance",
            description="Description",
            cadence=ControlCadence.ANNUAL,
            source_cadence="Annual",
            question="Is it implemented?",
            weight=5,
            maturity_criteria={str(level): f"Level {level}" for level in range(6)},
            content_hash=f"{counter + 20:064x}",
        )
        erl = SCFEvidenceRequest.objects.create(release=release, code="ERL-01")
        SCFEvidenceRequest.controls.through.objects.bulk_create(
            [SCFEvidenceRequest.controls.through(scfevidencerequest=erl, scfcontrol=control)]
        )
        source = SCFReferenceSource.objects.create(
            release=release,
            key=f"external-{counter}",
            name="Test law",
            raw_header="Test law",
            kind=ReferenceSourceKind.EXTERNAL,
            header_lines=["Test law"],
            mapping_count=1,
        )
        reference = SCFReference.objects.create(source=source, reference="Art. 1")
        SCFControlReferenceMapping.objects.create(control=control, reference=reference)
        return release, control, source

    return create


def configured_baseline(program, release, control, actor, *, parent_revision=None, mode=ExecutionMode.LOCAL):
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        parent_revision=parent_revision,
        revision=1,
        created_by=actor,
    )
    if parent_revision is None:
        BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="DSR")
    rebuild_baseline_controls(baseline)
    item = baseline.controls.get(control=control)
    item.owner = actor
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.execution_mode = mode
    item.save()
    return baseline, item


def complete_control_test(assessment, actor):
    test = ControlTest.objects.create(
        program_control=assessment.program_control,
        name="Control verification",
        objective="Verify implementation",
        procedure="Inspect evidence",
        expected_result="Control implemented",
    )
    approve_test(test)
    assessment.test_runs.update(result="PASS")
    run = add_assessment_test(assessment, actor, test.pk)
    run.result = "PASS"
    run.save()
