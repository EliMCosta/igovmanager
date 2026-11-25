from __future__ import annotations

import csv
import io
import re
from datetime import date, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from compliance.models import CatalogImportStatus, SCFCatalogImport
from core.models import AccessRole, AuditEvent, Capability, GovernanceSettings, Role, RoleAssignment
from governance.forms import ImportUploadForm
from governance.models import (
    Contract,
    ContractStatus,
    ExportFormat,
    ExportRequest,
    ImportBatch,
    ImportRowStatus,
    ImportStatus,
    InstrumentType,
    Supplier,
)
from governance.services.exports import generate_export
from governance.services.imports import (
    confirm_import,
    create_import_upload,
    stage_csv,
    stage_import_batch,
)
from governance.templatetags.igovmanager import status_class


@pytest.mark.django_db
@pytest.mark.parametrize(
    "column,value",
    [
        ("year", "1899"),
        ("year", "2201"),
        ("year", "99999999999999999999"),
        ("number", "C" * 61),
        ("supplier_name", "E" * 256),
        ("unit", "U" * 33),
        ("manager", "G" * 181),
        ("manager_registration", "M" * 81),
        ("technical_reviewer", "F" * 181),
        ("technical_reviewer_registration", "M" * 81),
        ("procurement_process", "P" * 81),
        ("payment_process", "P" * 81),
    ],
)
def test_import_validates_model_limits_before_confirmation(column, value, user_factory):
    raw = {
        "number": "1",
        "year": "2026",
        "supplier_name": "Supplier",
        "tax_id": "11222333000181",
        "tax_country": "BR",
        "object": "Service",
        "unit": "TIC",
        column: value,
    }
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=raw, delimiter=";")
    writer.writeheader()
    writer.writerow(raw)
    batch = stage_csv(output.getvalue().encode(), "limits.csv", user_factory(role=Role.ADMIN))
    row = batch.rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert any(column in message for message in row.messages)
    with pytest.raises(ValidationError, match="invalid lines"):
        confirm_import(batch)
    assert not Contract.objects.exists()


@pytest.mark.django_db
def test_import_reuses_unit_code_case_insensitively(unit, user_factory):
    from core.models import OrganizationUnit

    content = b"number;year;supplier_name;tax_id;tax_country;object;unit\n1;2026;Supplier;11222333000181;BR;Service;tic\n"
    batch = stage_csv(content, "unit.csv", user_factory(role=Role.ADMIN))
    confirm_import(batch)
    assert Contract.objects.get().unit_id == unit.pk
    assert OrganizationUnit.objects.count() == 1


@pytest.mark.django_db
def test_import_stores_unnumbered_placeholders_as_blank_number(unit, user_factory):
    content = (
        b"number;year;supplier_name;object;unit\n"
        b"S/N;2026;Supplier A;Service;TIC\n"
        b";2026;Supplier B;Service;TIC\n"
        b"47QTCA22D0001;;Supplier C;Service;\n"
    )
    confirm_import(stage_csv(content, "unnumbered.csv", user_factory(role=Role.ADMIN)))
    contracts = list(Contract.objects.order_by("supplier__legal_name").select_related("unit"))
    assert [contract.number for contract in contracts] == ["", "", "47QTCA22D0001"]
    assert [contract.display_number for contract in contracts] == [
        "No number/2026",
        "No number/2026",
        "47QTCA22D0001",
    ]
    assert contracts[2].year is None
    assert contracts[2].unit.code == "UNASSIGNED"


@pytest.mark.django_db
def test_export_distinguishes_zero_value_from_missing_value(unit, user_factory):
    from decimal import Decimal

    from governance.models import Supplier

    supplier = Supplier.objects.create(legal_name="Supplier")
    Contract.objects.create(
        number="ZERO",
        year=2026,
        object="No cost",
        unit=unit,
        supplier=supplier,
        current_value=Decimal("0.00"),
    )
    Contract.objects.create(
        number="UNKNOWN",
        year=2026,
        object="Value pending",
        unit=unit,
        supplier=supplier,
    )
    export = ExportRequest.objects.create(
        requested_by=user_factory(role=Role.CONTRACT_MANAGER), format=ExportFormat.CSV
    )
    generate_export(export)
    rows = {
        row["Contract"]: row
        for row in csv.DictReader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";")
    }
    assert rows["ZERO/2026"]["Current value"] == "0.00"
    assert rows["UNKNOWN/2026"]["Current value"] == ""


@pytest.fixture
def contract_csv() -> tuple[bytes, str]:
    """Build the representative CSV in memory so the suite is self-contained."""
    headers = [
        "number",
        "year",
        "supplier_name",
        "tax_id",
        "tax_country",
        "object",
        "unit",
        "manager",
        "manager_registration",
        "technical_reviewer",
        "technical_reviewer_registration",
        "status",
        "phase",
        "procurement_process",
        "payment_process",
        "renewal_started",
        "start_date",
        "end_date",
        "value",
        "addendum_1_start_date",
        "addendum_1_end_date",
        "addendum_1_value",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=headers, delimiter=";", lineterminator="\n")
    writer.writeheader()
    for index in range(1, 35):
        row = {
            "number": str(index),
            "year": 2026,
            "supplier_name": "Example Supplier Inc.",
            "tax_id": "11222333000181",
            "tax_country": "BR",
            "object": f"Continuous service {index}",
            "unit": "TIC",
            "manager": "Example Manager" if index <= 30 else "",
            "manager_registration": "1001",
            "technical_reviewer": "Example Inspector",
            "technical_reviewer_registration": "2001",
            "status": "NORMAL",
            "phase": "EXECUTION",
            "procurement_process": f"00001.{index:06d}/2026-00",
            "payment_process": f"00002.{index:06d}/2026-00",
            "renewal_started": "FALSE",
            "start_date": date(2026, 1, 1),
            "end_date": date(2026, 12, 31),
            "value": 100_000 + index,
        }
        if index == 1:
            row.update(
                {
                    "addendum_1_start_date": date(2027, 1, 1),
                    "addendum_1_end_date": date(2027, 12, 31),
                    "addendum_1_value": 110_000,
                }
            )
        writer.writerow(row)
    return b"\xef\xbb\xbf" + output.getvalue().encode(), "contracts-test.csv"


@pytest.mark.django_db
def test_csv_stages_and_imports_34_contracts(unit, user_factory, contract_csv):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    content, filename = contract_csv
    batch = stage_csv(content, filename, user)
    assert batch.summary == {"rows": 34, "VALID": 30, "WARNING": 4, "INVALID": 0}
    assert not batch.rows.filter(status=ImportRowStatus.INVALID).exists()
    confirm_import(batch)
    assert Contract.objects.count() == 34
    assert batch.rows.filter(status=ImportRowStatus.IMPORTED).count() == 34
    assert sum(contract.instruments.count() for contract in Contract.objects.all()) > 34


@pytest.mark.django_db
def test_uploaded_csv_is_staged_asynchronously_and_raw_content_is_removed(user_factory, contract_csv):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    content, filename = contract_csv
    batch = create_import_upload(content, filename, user)
    assert batch.status == "UPLOADED"
    assert batch.source_content
    batch = stage_import_batch(batch)
    assert batch.status == "VALIDATED"
    assert batch.source_content is None
    assert batch.rows.count() == 34


def test_contract_import_form_accepts_csv_and_rejects_xlsx():
    csv_form = ImportUploadForm(files={"file": SimpleUploadedFile("contracts.csv", b"number;year")})
    xlsx_form = ImportUploadForm(files={"file": SimpleUploadedFile("contracts.xlsx", b"PK")})

    assert csv_form.is_valid()
    assert not xlsx_form.is_valid()
    assert "CSV format" in xlsx_form.errors["file"][0]


@pytest.mark.django_db
def test_contract_import_api_accepts_csv_and_rejects_xlsx(client, user_factory, contract_csv):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    client.force_login(user)

    rejected = client.post(
        "/api/v1/operation/imports/upload/",
        {"file": SimpleUploadedFile("contracts.xlsx", b"PK")},
    )
    content, filename = contract_csv
    accepted = client.post(
        "/api/v1/operation/imports/upload/",
        {"file": SimpleUploadedFile(filename, content, content_type="text/csv")},
    )

    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "Send the file field with a CSV file."
    assert accepted.status_code == 202
    assert accepted.json()["batch"]["original_name"] == filename


@pytest.mark.django_db
def test_contract_import_manager_can_read_batches_without_separate_view_capability(client, user_factory):
    role = AccessRole.objects.create(
        code="CONTRACT_IMPORT_OPERATOR",
        name="Contract import operator",
    )
    role.capabilities.add(
        Capability.objects.get(pk="operation.contract-imports.read"),
        Capability.objects.get(pk="operation.contract-imports.import"),
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    batch = ImportBatch.objects.create(
        original_name="contracts-operator.csv",
        source_hash="3" * 64,
        source_content=b"contract upload",
        uploaded_by=user,
        summary={"rows": 1},
    )
    client.force_login(user)

    assert client.get(reverse("management:import-list")).status_code == 200
    assert client.get(reverse("management:import-detail", args=[batch.pk])).status_code == 200
    assert client.get("/api/v1/operation/imports/").status_code == 200
    assert client.get(f"/api/v1/operation/imports/{batch.pk}/").status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("format", "magic"),
    [
        (ExportFormat.CSV, b"\xef\xbb\xbf"),
        (ExportFormat.XLSX, b"PK"),
        (ExportFormat.PDF, b"%PDF"),
        (ExportFormat.HTML, b"<!doctype html>"),
    ],
)
def test_export_generation(format, magic, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    export = generate_export(ExportRequest.objects.create(requested_by=user, format=format))
    assert bytes(export.content).startswith(magic)
    assert export.status == "READY"
    assert export.expires_at is not None


@pytest.mark.django_db
def test_unit_auditor_cannot_access_another_users_export(client, unit, user_factory):
    owner = user_factory(role=Role.CONTRACT_MANAGER)
    auditor = user_factory(role=Role.AUDITOR, unit=unit)
    export = generate_export(ExportRequest.objects.create(requested_by=owner, format=ExportFormat.CSV))
    client.force_login(auditor)

    # Auditors may export findings, so the exports area opens, but only with their own files.
    listing = client.get(reverse("management:export-list"))
    assert listing.status_code in {200, 403}
    if listing.status_code == 200:
        assert export.filename not in listing.content.decode()
    assert client.get(reverse("management:export-detail", args=[export.pk])).status_code == 403
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 403


def _grant(user, code, capabilities, unit):
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.set(Capability.objects.filter(code__in=capabilities))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)


@pytest.mark.django_db
def test_export_only_includes_units_with_export_grant(unit, other_unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from governance.models import Supplier
    from governance.services.exports import request_export

    actor = user_factory(role=None)
    _grant(actor, "EXPORT_A", ["contracts.records.read", "contracts.records.export"], unit)
    _grant(actor, "READ_B", ["contracts.records.read"], other_unit)
    supplier = Supplier.objects.create(legal_name="Supplier")
    for scope, number in [(unit, "UNIT_A"), (other_unit, "UNIT_B")]:
        Contract.objects.create(number=number, year=2026, object=number, supplier=supplier, unit=scope)

    export, _ = request_export(actor=actor, format=ExportFormat.CSV)
    content = bytes(generate_export(export).content).decode("utf-8-sig")
    assert "UNIT_A/2026" in content
    assert "UNIT_B/2026" not in content
    with pytest.raises(PermissionDenied):
        request_export(actor=actor, format=ExportFormat.CSV, unit_id=str(other_unit.pk))


@pytest.mark.django_db
def test_unit_scoped_audit_export_grant_cannot_open_other_users_exports(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    auditor = user_factory(role=None)
    _grant(
        auditor,
        "UNIT_AUDITOR",
        [
            "contracts.records.read",
            "contracts.records.export",
            "operation.audit.read",
            "operation.audit.export",
        ],
        unit,
    )
    export = generate_export(ExportRequest.objects.create(requested_by=owner, format=ExportFormat.CSV))
    client.force_login(auditor)

    assert export.pk not in {
        item.pk for item in client.get(reverse("management:export-list")).context["page"]
    }
    assert client.get(reverse("management:export-detail", args=[export.pk])).status_code == 403
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 403


@pytest.mark.django_db
def test_operation_import_list_centralizes_contract_and_scf_batches(client, user_factory):
    admin = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    contract_batch = ImportBatch.objects.create(
        original_name="contracts.csv",
        source_hash="1" * 64,
        source_content=b"contract upload",
        uploaded_by=admin,
        summary={"rows": 1},
    )
    scf_batch = SCFCatalogImport.objects.create(
        original_name="scf.csv",
        source_hash="2" * 64,
        source_content=b"catalog upload",
        uploaded_by=admin,
        detected_version="2026.2",
        summary={"controls": 1534},
    )
    client.force_login(admin)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:import-list"))

    assert response.status_code == 200
    assert b"Contracts" in response.content
    assert b"SCF catalog" in response.content
    contract_row = next(
        item for item in response.context["page"].object_list if item["id"] == contract_batch.pk
    )
    assert contract_row["summary"] == "1 row"
    assert reverse("management:import-detail", args=[contract_batch.pk]).encode() in response.content
    assert reverse("management:scf-import-detail", args=[scf_batch.pk]).encode() in response.content
    assert reverse("management:import-upload").encode() in response.content
    assert b"scf-catalog/create/" not in response.content
    combined_queries = [query["sql"] for query in queries if "UNION ALL" in query["sql"]]
    assert combined_queries
    assert all("source_content" not in query for query in combined_queries)
    assert any("LIMIT" in query for query in combined_queries)

    filtered = client.get(
        reverse("management:import-list"),
        {"q": "scf", "type": "scf", "status": CatalogImportStatus.UPLOADED},
    )
    assert filtered.context["filter_total"] == 1
    assert [item["id"] for item in filtered.context["page"].object_list] == [scf_batch.pk]
    assert reverse("management:scf-import-detail", args=[scf_batch.pk]).encode() in filtered.content
    assert reverse("management:import-detail", args=[contract_batch.pk]).encode() not in filtered.content


@pytest.mark.django_db
def test_governance_manager_can_read_scf_import_history(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    response = client.get(reverse("management:import-list"))

    assert response.status_code == 200
    assert b"scf-catalog/create/" not in response.content
    assert reverse("management:import-upload").encode() not in response.content
    assert b"Operation" in response.content
    assert b"Imports" in response.content
    assert client.get("/manage/management/compliance/imports/").status_code == 404


def test_in_progress_import_statuses_are_not_styled_as_success():
    assert status_class("VALIDATING") == "info"
    assert status_class("PROCESSING") == "info"


def test_status_class_severity_codes_are_language_independent():
    """CRITICAL/HIGH/MEDIUM/LOW map by stored code, not by the active UI language."""
    expected = {
        "CRITICAL": "danger",
        "HIGH": "warning",
        "MEDIUM": "info",
        "LOW": "success",
    }
    for language in ("en", "pt-br", "es"):
        with translation.override(language):
            for code, tone in expected.items():
                assert status_class(code) == tone, f"{code} ({language}) should map to {tone}"


def test_status_class_keeps_stored_codes_reachable_after_the_backend_phase():
    """Codes added/unblocked by earlier tasks still get a sensible, non-language-dependent tone."""
    assert status_class("REVOKED") == "danger"  # ControlException, sibling of REJECTED/EXPIRED
    assert status_class("EXPIRED") == "danger"  # PlanningExecutionAuthorization decision
    assert status_class("CANCELLED") == "secondary"  # FindingAction/ChangeAssessment terminal state
    assert status_class("IN_PROGRESS") == "info"  # FindingAction/ExternalAuditDiligence active work
    assert status_class("SUBMITTED") == "warning"  # FindingResponse/DiligenceResponse awaiting review
    assert status_class("REQUESTED") == "warning"  # DeadlineExtension/ControlException awaiting decision
    assert status_class("SENT") == "success"  # FindingResponse/DiligenceResponse dispatched


@pytest.mark.django_db
def test_import_template_csv_header_matches_importer_and_example_row_validates(client, unit, user_factory):
    from governance.services.imports import TEMPLATE_EXAMPLE_ROW, TEMPLATE_HEADERS, stage_csv

    admin = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    client.force_login(admin)

    response = client.get(reverse("management:import-template"))
    assert response.status_code == 200
    text = response.content.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text), delimiter=";")
    header = next(reader)
    example = next(reader)
    assert header == list(TEMPLATE_HEADERS)
    assert example == [str(TEMPLATE_EXAMPLE_ROW[column]) for column in TEMPLATE_HEADERS]

    batch = stage_csv(response.content, "contracts-template.csv", admin)
    row = batch.rows.get()
    assert row.status == ImportRowStatus.VALID, row.messages
    confirm_import(batch)
    assert Contract.objects.get().display_number == "123/2026"
    assert 'filename="contracts-template.csv"' in response["Content-Disposition"]


def test_import_template_example_and_hints_name_no_country_or_process_format():
    import re

    from governance.services.imports import TEMPLATE_EXAMPLE_ROW, import_column_guidance

    assert TEMPLATE_EXAMPLE_ROW["tax_country"] == ""
    assert not re.search(r"\d{5}\.\d{6}", TEMPLATE_EXAMPLE_ROW["procurement_process"])
    assert not re.search(r"\d{5}\.\d{6}", TEMPLATE_EXAMPLE_ROW["payment_process"])
    hints = {item["name"]: item["hint"] for item in import_column_guidance()}
    assert "BR" not in hints["tax_country"]
    assert not re.search(r"[À-ÿ]|Fornecedor|Nome do", " ".join(map(str, TEMPLATE_EXAMPLE_ROW.values())))


@pytest.mark.django_db
def test_import_upload_page_shows_template_link_and_columns_table(client, user_factory):
    admin = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    client.force_login(admin)

    response = client.get(reverse("management:import-upload"))

    assert response.status_code == 200
    body = response.content.decode()
    assert reverse("management:import-template") in body
    assert "supplier_name" in body


@pytest.mark.django_db
def test_import_keeps_the_renewal_decision_of_a_row_whose_addendum_extends_the_term(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    today = timezone.localdate()
    original_end, addendum_end = today + timedelta(days=30), today + timedelta(days=200)
    content = (
        "number;year;supplier_name;object;unit;renewal_decision;renewal_started;start_date;end_date;value;"
        "addendum_1_start_date;addendum_1_end_date;addendum_1_value\n"
        f"EXT-1;2026;Supplier A;Service;TIC;WILL_NOT_RENEW;TRUE;{today - timedelta(days=300)};{original_end};100;"
        f"{original_end + timedelta(days=1)};{addendum_end};110\n"
    ).encode()
    confirm_import(stage_csv(content, "a.csv", admin))
    contract = Contract.objects.get()
    assert (contract.current_end_date, contract.renewal_decision) == (addendum_end, "WILL_NOT_RENEW")
    assert contract.renewal_started_at == today


@pytest.mark.django_db
def test_import_rejects_a_renewal_recorded_before_the_window_opens(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    today = timezone.localdate()
    window = GovernanceSettings.load().start_renewal_days
    rows = "".join(
        f"FAR-{index};2026;Supplier A;Service;TIC;{decision};{started};{today};{end};100\n"
        for index, (decision, started, end) in enumerate(
            [
                ("RENEW", "", today + timedelta(days=window + 1)),
                ("", "TRUE", today + timedelta(days=window + 1)),
                ("RENEW", "TRUE", today + timedelta(days=window)),
            ]
        )
    )
    content = (
        "number;year;supplier_name;object;unit;renewal_decision;renewal_started;start_date;end_date;value\n"
        + rows
    ).encode()
    batch = stage_csv(content, "far.csv", admin)
    by_number = {row.normalized_data["number"]: row for row in batch.rows.all()}
    assert by_number["FAR-0"].status == ImportRowStatus.INVALID
    assert "renewal decision can only be recorded" in " ".join(by_number["FAR-0"].messages)
    assert by_number["FAR-1"].status == ImportRowStatus.INVALID
    assert "renewal can only start" in " ".join(by_number["FAR-1"].messages)
    assert by_number["FAR-2"].status != ImportRowStatus.INVALID  # the last day of the window still counts


@pytest.mark.django_db
def test_import_window_reads_the_stored_contract(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    today = timezone.localdate()
    window = GovernanceSettings.load().start_renewal_days
    header = (
        "number;year;supplier_name;object;unit;renewal_decision;renewal_started;start_date;end_date;value;"
        "addendum_1_start_date;addendum_1_end_date;addendum_1_value\n"
    )
    near, far = today + timedelta(days=window), today + timedelta(days=window + 100)
    confirm_import(
        stage_csv(
            (
                header
                + f"KEEP-1;2026;Supplier A;Service;TIC;;;{today};{far};100;;;\n"
                + f"ADD-1;2026;Supplier A;Service;TIC;;;{today};{near};100;{near};{far};110\n"
            ).encode(),
            "seed.csv",
            admin,
        )
    )
    # A decision recorded before the window rule existed is kept, not re-validated.
    Contract.objects.filter(number="KEEP-1").update(renewal_decision="RENEW", renewal_started_at=today)
    rows = (
        f"KEEP-1;2026;Supplier A;Service;TIC;RENEW;TRUE;{today};{far};100;;;\n"
        # The stored addendum still ends the term outside the window.
        f"ADD-1;2026;Supplier A;Service;TIC;RENEW;;{today};{near};100;;;\n"
    )
    batch = stage_csv((header + rows).encode(), "again.csv", admin)
    by_number = {row.normalized_data["number"]: row for row in batch.rows.all()}
    assert by_number["KEEP-1"].status != ImportRowStatus.INVALID
    assert by_number["ADD-1"].status == ImportRowStatus.INVALID


@pytest.mark.django_db
def test_import_records_an_administrative_change_without_end_date(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    content = (
        b"number;year;supplier_name;object;unit;start_date;end_date;value;"
        b"amendment_1_start_date;amendment_1_end_date;amendment_1_value\n"
        b"ADJ-1;2026;Supplier A;Service;TIC;2026-01-01;2026-12-31;100;2026-06-01;2028-12-31;108\n"
    )
    confirm_import(stage_csv(content, "a.csv", admin))
    contract = Contract.objects.get()
    apostille = contract.instruments.get(instrument_type=InstrumentType.APOSTILLE)
    assert (apostille.start_date, apostille.end_date, apostille.value) == (date(2026, 6, 1), None, 108)
    assert (contract.current_end_date, contract.current_value) == (date(2026, 12, 31), 108)


@pytest.mark.django_db
def test_import_keeps_lifecycle_cells_left_blank_and_refuses_closing(unit, user_factory):
    from governance.models import FinancialEntry

    admin = user_factory(role=Role.ADMIN)
    header = b"number;year;supplier_name;object;unit;status\n"
    confirm_import(stage_csv(header + b"LC-1;2026;Supplier A;Service;TIC;\n", "a.csv", admin))
    started = date(2026, 1, 5)
    Contract.objects.update(renewal_decision="WILL_NOT_RENEW", renewal_started_at=started)
    confirm_import(stage_csv(header + b"LC-1;2026;Supplier A;Changed;TIC;\n", "b.csv", admin))
    contract = Contract.objects.get()
    assert (contract.object, contract.renewal_decision, contract.renewal_started_at) == (
        "Changed",
        "WILL_NOT_RENEW",
        started,
    )
    batch = stage_csv(header + b"LC-1;2026;Supplier A;Service;TIC;CLOSED\n", "c.csv", admin)
    assert batch.rows.get().status == ImportRowStatus.INVALID
    # Unnumbered rows match their contract by supplier, so they cannot close it either.
    confirm_import(stage_csv(header + b";2026;Supplier U;Service;TIC;\n", "u.csv", admin))
    batch = stage_csv(header + b";2026;Supplier U;Service;TIC;CLOSED\n", "u2.csv", admin)
    assert batch.rows.get().status == ImportRowStatus.INVALID

    staged_before = stage_csv(header + b"LC-1;2026;Supplier B;Service;TIC;\n", "d-before.csv", admin)
    FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        amount=1,
        reference="NE-1",
        occurred_on=started,
        fiscal_year=2026,
    )
    # Staging after history exists catches it upfront; confirming an earlier batch refuses it too.
    staged_after = stage_csv(header + b"LC-1;2026;Supplier B;Service updated;TIC;\n", "d.csv", admin)
    assert staged_after.rows.get().status == ImportRowStatus.INVALID
    assert "supplier cannot change" in " ".join(staged_after.rows.get().messages)
    batch = confirm_import(staged_before)
    assert batch.status == "FAILED" and "supplier cannot change" in batch.error


@pytest.mark.django_db
def test_import_refuses_to_move_a_contract_with_dependents_to_another_unit(unit, user_factory):
    from governance.models import FinancialEntry

    admin = user_factory(role=Role.ADMIN)
    header = b"number;year;supplier_name;object;unit\n"
    confirm_import(stage_csv(header + b"MV-1;2026;Supplier A;Service;TIC\n", "a.csv", admin))
    # Nothing depends on the unit yet: the move is accepted, then back.
    confirm_import(stage_csv(header + b"MV-1;2026;Supplier A;Moved;ADM\n", "b.csv", admin))
    confirm_import(stage_csv(header + b"MV-1;2026;Supplier A;Back;TIC\n", "c.csv", admin))
    contract = Contract.objects.get()
    FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        amount=1,
        reference="NE-1",
        occurred_on=date(2026, 1, 5),
        fiscal_year=2026,
    )
    batch = stage_csv(header + b"MV-1;2026;Supplier A;Changed;ADM\n", "d.csv", admin)
    row = batch.rows.get()
    assert row.status == ImportRowStatus.INVALID and "Move or close the linked records" in " ".join(
        row.messages
    )
    # The same unit still merges.
    assert stage_csv(header + b"MV-1;2026;Supplier A;Changed;TIC\n", "e.csv", admin).rows.get().status != (
        ImportRowStatus.INVALID
    )


@pytest.mark.django_db
def test_import_confirmation_refuses_a_unit_move_once_the_contract_has_dependents(unit, user_factory):
    from governance.models import FinancialEntry

    admin = user_factory(role=Role.ADMIN)
    header = b"number;year;supplier_name;object;unit\n"
    confirm_import(stage_csv(header + b"MC-1;2026;Supplier A;Service;TIC\n", "a.csv", admin))
    batch = stage_csv(header + b"MC-1;2026;Supplier A;Service;ADM\n", "b.csv", admin)
    assert batch.rows.get().status != ImportRowStatus.INVALID  # no dependents at staging
    FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=Contract.objects.get(),
        entry_type="COMMITMENT",
        amount=1,
        reference="NE-1",
        occurred_on=date(2026, 1, 5),
        fiscal_year=2026,
    )
    batch = confirm_import(batch)
    assert batch.status == "FAILED"
    # Line 2 is the file line, header included.
    assert batch.error.startswith("Line 2:")
    assert "Move or close the linked records" in batch.error
    assert Contract.objects.get().unit.code == "TIC"


def _stored_contract(unit, **extra):
    from governance.models import ContractInstrument, Supplier

    supplier = Supplier.objects.create(legal_name="Acme Ltd", tax_id="11222333000181", tax_country="BR")
    contract = Contract.objects.create(
        number="C-1", year=2026, object="Support", supplier=supplier, unit=unit, **extra
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        value=100000,
    )
    contract.recalculate()
    return contract


@pytest.mark.django_db
def test_import_keeps_unit_phase_and_processes_left_blank_on_an_existing_contract(
    unit, other_unit, user_factory
):
    contract = _stored_contract(
        other_unit, phase="PLANNING", procurement_process="PROC-77", payment_process="PAY-9"
    )
    content = (
        b"number;year;supplier_name;tax_id;tax_country;object;unit;phase;procurement_process;payment_process\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Support;;;;\n"
        b"NEW-1;2026;Acme Ltd;11222333000181;BR;Support;;;;\n"
    )
    batch = stage_csv(content, "again.csv", user_factory(role=Role.ADMIN))
    staged = {row.normalized_data["number"]: row for row in batch.rows.all()}
    assert "Pending unit" not in staged["C-1"].messages
    assert not any("Changes the existing contract" in message for message in staged["C-1"].messages)
    assert "Pending unit" in staged["NEW-1"].messages
    confirm_import(batch)
    contract.refresh_from_db()
    assert (contract.unit, contract.phase, contract.procurement_process, contract.payment_process) == (
        other_unit,
        "PLANNING",
        "PROC-77",
        "PAY-9",
    )
    created = Contract.objects.get(number="NEW-1")
    assert (created.unit.code, created.phase) == ("UNASSIGNED", "EXECUTION")


@pytest.mark.django_db
def test_a_batch_staged_with_the_old_blank_cell_defaults_confirms_with_the_current_rules(
    unit, other_unit, user_factory
):
    from core.models import OrganizationUnit

    contract = _stored_contract(
        other_unit, phase="PLANNING", procurement_process="PROC-77", payment_process="PAY-9"
    )
    OrganizationUnit.objects.get_or_create(code="UNASSIGNED", defaults={"name": "Unassigned"})
    content = (
        b"number;year;supplier_name;tax_id;tax_country;object;unit;phase;procurement_process;payment_process\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Support;;;;\n"
    )
    batch = stage_csv(content, "before-deploy.csv", user_factory(role=Role.ADMIN))
    # Staged before the blank-cell rule: blank cells were stored as the defaults of a new contract.
    row = batch.rows.get()
    row.normalized_data |= {
        "unit": "UNASSIGNED",
        "phase": "EXECUTION",
        "procurement_process": "",
        "payment_process": "",
    }
    row.save(update_fields=["normalized_data"])
    confirm_import(batch)
    contract.refresh_from_db()
    assert (contract.unit, contract.phase, contract.procurement_process, contract.payment_process) == (
        other_unit,
        "PLANNING",
        "PROC-77",
        "PAY-9",
    )


@pytest.mark.django_db
def test_a_validated_batch_whose_cells_are_now_refused_fails_with_the_line_and_applies_nothing(user_factory):
    content = (
        b"number;year;supplier_name;tax_id;tax_country;object;unit\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Support;TIC\n"
        b"C-2;2026;Beta Ltd;;;Hosting;TIC\n"
    )
    batch = stage_csv(content, "changed-rules.csv", user_factory(role=Role.ADMIN))
    assert batch.status == ImportStatus.VALIDATED
    # A cell today's rules cannot read, as if the rules changed between staging and confirmation.
    row = batch.rows.get(row_number=2)
    row.raw_data |= {"year": "20x6"}
    row.save(update_fields=["raw_data"])
    suppliers = Supplier.objects.count()
    confirm_import(batch)
    batch.refresh_from_db()
    assert batch.status == ImportStatus.FAILED
    assert batch.error.startswith("Line 2: ")
    assert not Contract.objects.filter(number__in=["C-1", "C-2"]).exists()
    assert Supplier.objects.count() == suppliers


@pytest.mark.django_db
def test_import_merges_the_original_instrument_cell_by_cell_and_previews_the_change(unit, user_factory):
    contract = _stored_contract(
        unit, phase="PLANNING", procurement_process="PROC-77", payment_process="PAY-9"
    )
    admin = user_factory(role=Role.ADMIN)
    header = b"number;year;supplier_name;tax_id;tax_country;object;unit;end_date\n"
    batch = stage_csv(
        header + b"C-1;2026;Acme Ltd;11222333000181;BR;Support;ADM;2027-12-31\n", "end.csv", admin
    )
    assert batch.rows.get().messages[-1] == (
        "Changes the existing contract: unit: TIC → ADM; end_date: 2026-12-31 → 2027-12-31"
    )
    confirm_import(batch)
    original = contract.instruments.get()
    contract.refresh_from_db()
    assert (original.start_date, original.end_date, original.value) == (
        date(2026, 1, 1),
        date(2027, 12, 31),
        100000,
    )
    assert (contract.current_value, contract.current_end_date) == (100000, date(2027, 12, 31))
    # Columns missing from the file keep what the contract records.
    assert (contract.phase, contract.procurement_process, contract.payment_process) == (
        "PLANNING",
        "PROC-77",
        "PAY-9",
    )
    # The same cells again change nothing, and an end before the stored start is refused.
    batch = stage_csv(
        header + b"C-1;2026;Acme Ltd;11222333000181;BR;Support;adm;2027-12-31\n", "same.csv", admin
    )
    assert not any("Changes the existing contract" in message for message in batch.rows.get().messages)
    batch = stage_csv(
        header + b"C-1;2026;Acme Ltd;11222333000181;BR;Support;ADM;2025-12-31\n", "back.csv", admin
    )
    row = batch.rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert "Invalid chronology in instrument 0" in row.messages


@pytest.mark.django_db
def test_import_confirmation_fails_an_instrument_turned_backwards_after_staging(unit, user_factory):
    from governance.models import ImportStatus

    contract = _stored_contract(unit)
    content = (
        b"number;year;supplier_name;tax_id;tax_country;object;unit;start_date;end_date\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Support;TIC;;2026-03-31\n"
    )
    batch = stage_csv(content, "late.csv", user_factory(role=Role.ADMIN))
    assert batch.rows.get().status != ImportRowStatus.INVALID
    contract.instruments.update(start_date=date(2026, 6, 1))
    batch = confirm_import(batch)
    assert (batch.status, batch.error) == (ImportStatus.FAILED, "Line 2: Invalid chronology in instrument 0")
    original = contract.instruments.get()
    assert (original.start_date, original.end_date) == (date(2026, 6, 1), date(2026, 12, 31))


@pytest.mark.django_db
def test_import_preview_lists_the_renewal_cells_it_changes(unit, user_factory):
    contract = _stored_contract(unit)
    Contract.objects.filter(pk=contract.pk).update(
        renewal_decision="WILL_NOT_RENEW", renewal_started_at=date(2026, 9, 1)
    )
    content = (
        b"number;year;supplier_name;tax_id;tax_country;object;unit;renewal_decision;renewal_started\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Support;TIC;UNDECIDED;FALSE\n"
    )
    row = stage_csv(content, "renewal.csv", user_factory(role=Role.ADMIN)).rows.get()
    assert row.messages[-1] == (
        "Changes the existing contract: renewal_decision: WILL_NOT_RENEW → UNDECIDED; "
        "renewal_started: TRUE → FALSE"
    )


@pytest.mark.django_db
def test_import_refuses_a_closed_phase_cell(unit, user_factory):
    _stored_contract(unit)
    content = b"number;year;supplier_name;tax_id;tax_country;object;unit;phase\nC-1;2026;Acme Ltd;11222333000181;BR;Support;TIC;CLOSED\n"
    row = stage_csv(content, "phase.csv", user_factory(role=Role.ADMIN)).rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert "phase: invalid option (CLOSED)." in row.messages


@pytest.fixture
def reported_contracts(unit, other_unit):
    """Two units, an expired, a dated and an undated contract, with a ledger that has a reversal.

    A just-closed contract with a value stays out of every figure and is only listed as recently closed.
    """
    from datetime import timedelta
    from decimal import Decimal

    from django.utils import timezone

    from governance.models import ContractInstrument, FinancialEntry, Supplier

    today = timezone.localdate()
    supplier = Supplier.objects.create(legal_name='=HYPERLINK("x") </script><script>alert(1)</script>')
    dated = Contract.objects.create(number="DATED", year=2026, object="Dated", supplier=supplier, unit=unit)
    expired = Contract.objects.create(
        number="OLD", year=2026, object="Old", supplier=supplier, unit=other_unit
    )
    Contract.objects.create(number="UNDATED", year=2026, object="Undated", supplier=supplier, unit=unit)
    closed = Contract.objects.create(
        number="CLOSED", year=2026, object="Closed", supplier=supplier, unit=unit
    )
    for contract, end, value in [
        (dated, today + timedelta(days=10), 1000),
        (expired, today - timedelta(days=5), 500),
        (closed, today - timedelta(days=20), 900),
    ]:
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type="ORIGINAL",
            sequence=0,
            start_date=today - timedelta(days=300),
            end_date=end,
            value=value,
        )

    def entry(entry_type, amount, reference, **extra):
        return FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=dated,
            entry_type=entry_type,
            amount=Decimal(amount),
            reference=reference,
            occurred_on=today,
            fiscal_year=today.year,
            **extra,
        )

    entry("COMMITMENT", "600", "C1")
    entry("SETTLEMENT", "400", "S1")
    payment = entry("PAYMENT", "300", "P1")
    entry("REVERSAL", "100", "R1", reversal_of=payment)
    entry("ADJUSTMENT", "50", "A1")
    Contract.objects.filter(pk=closed.pk).update(status=ContractStatus.CLOSED, active=False)
    AuditEvent.append(action="WORKFLOW_CLOSE", object_type="governance.contract", object_id=str(closed.pk))
    return dated, expired


@pytest.mark.django_db
def test_contract_report_figures_agree_with_contract_records(reported_contracts, user_factory):
    from decimal import Decimal

    from governance.services.contract_report import build_contract_report

    dated, _ = reported_contracts
    contracts = list(
        Contract.objects.select_related("supplier", "unit").prefetch_related("assignments", "instruments")
    )
    report = build_contract_report(contracts)
    row = next(item for item in report["rows"] if item["number"] == "DATED/2026")
    dated.refresh_from_db()
    assert (
        (row["committed"], row["settled"], row["paid"], row["balance"])
        == (
            dated.committed_amount,
            dated.settled_amount,
            dated.paid_amount,
            dated.available_balance,
        )
        == (Decimal("600"), Decimal("400"), Decimal("200"), Decimal("450"))
    )

    kpis = {kpi["key"]: kpi["value"] for kpi in report["kpis"]}
    # The dated contract is urgent, the old one expired and the undated one has no end date.
    assert (kpis["count"], kpis["value"], kpis["action"]) == (3, 1500, 3)
    charts = {chart["key"]: chart for chart in report["breakdowns"]}
    horizons = {item["key"]: item["count"] for item in charts["horizon"]["slices"]}
    assert kpis["expired"] == horizons["expired"] == 1
    assert kpis["pending"] == len(report["pending"])
    assert kpis["paid"] == 200
    for chart in report["breakdowns"]:
        measure = chart["measure"]
        assert sum(item[measure] for item in chart["slices"]) == chart["total"]
        if chart["key"] == "state":
            assert chart["total"] == 3
    execution = {item["key"]: item["value"] for item in charts["execution"]["slices"]}
    # 1050 (value + adjustment) for DATED and 500 for OLD: 200 paid, 200 recognized unpaid, 200 committed only.
    assert execution == {"paid": 200, "unpaid": 200, "unrecognized": 200, "uncommitted": 950}
    this_month = report["finance_months"][-1]
    assert (this_month["committed"], this_month["settled"], this_month["paid"]) == (600, 400, 200)
    assert sum(month["count"] for month in report["expiry_months"]) == 1
    assert [row["number"] for row in report["recently_closed"]] == ["CLOSED/2026"]
    later = build_contract_report(contracts, today=timezone.localdate() + timedelta(days=181))
    assert later["recently_closed"] == [] and len(later["closed_rows"]) == 1


@pytest.mark.django_db
def test_contract_report_counts_past_ends_as_expired_and_leaves_unvalued_payments_out_of_the_share(
    reported_contracts,
):
    from decimal import Decimal

    from governance.models import FinancialEntry
    from governance.services.contract_report import build_contract_report

    _, expired = reported_contracts
    today = date(2026, 10, 15)
    Contract.objects.filter(number="DATED").update(current_end_date=date(2026, 12, 1))
    # Ended earlier in the reference month and not to be renewed: expired, not ending.
    Contract.objects.filter(pk=expired.pk).update(
        current_end_date=date(2026, 10, 1), renewal_decision="WILL_NOT_RENEW"
    )
    for entry_type, reference in (("SETTLEMENT", "S2"), ("PAYMENT", "P2")):
        FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=Contract.objects.get(number="UNDATED"),
            entry_type=entry_type,
            amount=Decimal("5000"),
            reference=reference,
            occurred_on=today,
            fiscal_year=today.year,
        )
    contracts = Contract.objects.select_related("supplier", "unit").prefetch_related(
        "assignments", "instruments"
    )
    report = build_contract_report(contracts, today=today)
    assert [row["number"] for row in report["expiring"]] == ["DATED/2026"]
    assert {kpi["key"]: kpi["value"] for kpi in report["kpis"]}["expired"] == 1
    assert sum(month["count"] for month in report["expiry_months"]) == len(report["expiring"])
    # 200 paid on DATED over its 1050 and OLD's 500; the unvalued contract's payment has no base.
    assert report["totals"]["paid_share"] == pytest.approx(Decimal("200") * 100 / 1550)


@pytest.mark.django_db
def test_contract_xlsx_opens_on_an_overview_with_pie_charts(reported_contracts, user_factory):
    import zipfile

    from openpyxl import load_workbook

    user = user_factory(role=Role.CONTRACT_MANAGER)
    export = generate_export(ExportRequest.objects.create(requested_by=user, format=ExportFormat.XLSX))
    workbook = load_workbook(io.BytesIO(bytes(export.content)))
    assert workbook.sheetnames == [
        "Overview",
        "Monthly follow-up",
        "Requiring action",
        "Ending in 12 months",
        "Financial execution",
        "By unit",
        "By supplier",
        "Pending items",
        "Contracts",
        "Recently closed",
    ]
    values = {row[0]: row[1:4] for row in workbook["Overview"].iter_rows(values_only=True) if row and row[0]}
    assert values["Contracts"][0] == 3
    assert values["Current value"][1] == 1500
    assert values["No date"][:2] == (1, 0)
    assert values["Ends within 30 days"][:2] == (1, 1000)
    with zipfile.ZipFile(io.BytesIO(bytes(export.content))) as archive:
        charts = [archive.read(name) for name in archive.namelist() if name.startswith("xl/charts/chart")]
    assert sum(b"pieChart>" in chart for chart in charts) == 4
    assert sum(b"barChart>" in chart for chart in charts) == 2
    register = list(workbook["Contracts"].iter_rows(values_only=True))
    header = register[0]
    dated = next(row for row in register if row[0] == "DATED/2026")
    assert dated[header.index("Paid")] == 200 and "Available balance" not in header
    # Untrusted text stays literal.
    assert dated[1].startswith("'=")
    finance = list(workbook["Financial execution"].iter_rows(values_only=True))
    assert finance[-1][0] == "Total" and finance[-1][finance[0].index("Paid")] == 200


@pytest.mark.django_db
def test_contract_html_export_is_an_offline_interactive_report(reported_contracts, user_factory, client):
    import json
    import re

    user = user_factory(role=Role.CONTRACT_MANAGER)
    export = generate_export(ExportRequest.objects.create(requested_by=user, format=ExportFormat.HTML))
    html = bytes(export.content).decode()
    assert export.filename.endswith(".html") and export.content_type.startswith("text/html")
    assert "default-src 'none'" in html
    assert "<script>alert(1)" not in html
    assert html.count('<svg class="pie"') == 4
    data = json.loads(
        re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html).group(1)
    )
    assert sorted(contract["unit"] for contract in data["contracts"]) == ["ADM", "TIC", "TIC"]
    assert html.count('<tr data-id="') >= 3 * 3  # finance, register and pending lists cover every contract
    assert html.count("CLOSED/2026") == 1  # only in the recently closed list
    client.force_login(user)
    response = client.get(reverse("management:export-download", args=[export.pk]))
    assert response["Content-Disposition"] == f'attachment; filename="{export.filename}"'
    assert response["Content-Security-Policy"].startswith("sandbox")


@pytest.mark.browser
@pytest.mark.django_db
@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
def test_contract_html_filters_recalculate_financial_totals(
    reported_contracts, user_factory, tmp_path, language
):
    import json
    import subprocess
    from copy import copy

    from core.localization import organization_locale, organization_settings
    from governance.models import FinancialEntry

    # The browser script formats totals in reais.
    profile = copy(organization_settings())
    profile.currency = "BRL"
    profile.save()
    # Its payments contribute to the total, but have no base for the paid percentage.
    for entry_type in ("SETTLEMENT", "PAYMENT"):
        FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=Contract.objects.get(number="UNDATED"),
            entry_type=entry_type,
            amount=5000,
            reference="UNVALUED",
            occurred_on=timezone.localdate(),
            fiscal_year=timezone.localdate().year,
        )
    with organization_locale(language=language):
        export = ExportRequest.objects.create(
            requested_by=user_factory(role=Role.CONTRACT_MANAGER),
            format=ExportFormat.HTML,
        )
    export = generate_export(export)
    assert export.status == "READY", export.error
    path = tmp_path / "report.html"
    path.write_bytes(bytes(export.content))
    result = subprocess.run(
        ["node", "tests/acceptance/contract-report.browser.cjs"],
        input=json.dumps({"url": path.as_uri(), "language": language}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db
def test_contract_report_chart_geometry_ignores_decimal_comma_locales(reported_contracts):
    import re

    from governance.services.contract_report import build_contract_report, render_report

    contracts = Contract.objects.select_related("supplier", "unit").prefetch_related(
        "assignments", "instruments"
    )
    with translation.override("pt-br"):
        html = render_report(build_contract_report(contracts), interactive=True)
    assert "Relatório de gestão de contratos" in html
    numbers = re.findall(r'\b(?:x|y|width|height|x1|x2|y1|y2|data-v)="([^"]*)"', html)
    assert numbers and all(re.fullmatch(r"-?[\d.]*|\d{4}-\d{2}-\d{2}", value) for value in numbers)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "running,message",
    [
        (False, "Request limit reached. Try again in 10 minutes."),
        (True, "Your previous requests are still being processed. Try again in 1 minute."),
    ],
)
def test_export_limit_sends_the_user_back_with_a_translated_wait(client, user_factory, running, message):
    from django.contrib.messages import get_messages

    from governance.services.exports import request_export

    user = user_factory(role=Role.CONTRACT_MANAGER)
    if running:
        for _ in range(2):
            request_export(actor=user, format="CSV")
    else:
        for _ in range(5):
            ExportRequest.objects.create(requested_by=user, format=ExportFormat.CSV)
    client.force_login(user)
    contracts = reverse("management:contract-list")
    response = client.post(
        reverse("management:export-create", args=["HTML"]),
        {"resource": "CONTRACTS"},
        HTTP_REFERER=f"http://testserver{contracts}",
    )
    assert response.status_code == 302 and response["Location"].endswith(contracts)
    assert [str(sent) for sent in get_messages(response.wsgi_request)] == [message]
    outside = client.post(
        reverse("management:export-create", args=["HTML"]),
        {"resource": "CONTRACTS"},
        HTTP_REFERER="https://attacker.example/",
    )
    assert outside["Location"].startswith(reverse("management:export-list"))


@pytest.mark.django_db
def test_operation_import_list_names_who_sent_the_file(client, user_factory):
    sender = user_factory(role=Role.CONTRACT_MANAGER)
    sender.first_name, sender.last_name = "Elena", "Contracts"
    sender.save()
    ImportBatch.objects.create(
        original_name="contracts.csv",
        source_hash="3" * 64,
        source_content=b"contract upload",
        uploaded_by=sender,
        summary={"rows": 1},
    )
    client.force_login(sender)
    html = client.get(reverse("management:import-list")).content.decode()
    assert re.search(r"<td(?:\s[^>]*)?>Elena Contracts</td>", html)
    assert not re.search(rf"<td(?:\s[^>]*)?>{re.escape(sender.username)}</td>", html)


IMPORT_HEADER = b"number;year;supplier_name;tax_id;tax_country;object;unit"


@pytest.mark.django_db
def test_import_refuses_a_row_matching_a_closed_contract(unit, user_factory):
    contract = _stored_contract(unit)
    Contract.objects.filter(pk=contract.pk).update(status=ContractStatus.CLOSED, active=False)
    content = (
        IMPORT_HEADER + b";status;addendum_1_start_date;addendum_1_end_date;addendum_1_value\n"
        b"C-1;2026;Acme Ltd;11222333000181;BR;Changed subject;TIC;;2027-01-01;2027-12-31;5000\n"
    )
    batch = stage_csv(content, "closed.csv", user_factory(role=Role.ADMIN))
    row = batch.rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert "A closed contract is read-only; reopen it to make changes." in row.messages
    with pytest.raises(ValidationError, match="invalid lines"):
        confirm_import(batch)
    contract.refresh_from_db()
    assert contract.object == "Support"
    assert not contract.instruments.filter(instrument_type=InstrumentType.ADDENDUM).exists()


@pytest.mark.django_db
def test_import_refuses_renew_and_a_renewal_start_on_an_expired_contract(unit, user_factory):
    from governance.models import ContractInstrument, Supplier

    supplier = Supplier.objects.create(legal_name="Acme Ltd", tax_id="11222333000181", tax_country="BR")
    today = timezone.localdate()
    for number in ("E-1", "E-2", "E-3"):
        contract = Contract.objects.create(
            number=number, year=2026, object="Expired", supplier=supplier, unit=unit
        )
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL,
            sequence=0,
            start_date=today - timedelta(days=400),
            end_date=today - timedelta(days=5),
            value=10,
        )
        contract.recalculate()
    content = (
        IMPORT_HEADER + b";renewal_decision;renewal_started\n"
        b"E-1;2026;Acme Ltd;11222333000181;BR;Expired;TIC;RENEW;\n"
        b"E-2;2026;Acme Ltd;11222333000181;BR;Expired;TIC;;TRUE\n"
        b"E-3;2026;Acme Ltd;11222333000181;BR;Expired;TIC;WILL_NOT_RENEW;\n"
    )
    batch = stage_csv(content, "expired.csv", user_factory(role=Role.ADMIN))
    by_number = {row.normalized_data["number"]: row for row in batch.rows.all()}
    ended = "The term has ended; an expired contract cannot be renewed."
    assert by_number["E-1"].status == ImportRowStatus.INVALID and ended in by_number["E-1"].messages
    assert by_number["E-2"].status == ImportRowStatus.INVALID and ended in by_number["E-2"].messages
    # Not renewing can still be recorded after the term.
    assert by_number["E-3"].status != ImportRowStatus.INVALID


@pytest.mark.django_db
def test_import_refuses_rows_that_match_one_contract_ambiguously(unit, user_factory):
    from governance.models import Supplier

    admin = user_factory(role=Role.ADMIN)
    content = (
        IMPORT_HEADER + b"\n"
        b";2026;Acme Ltd;11222333000181;BR;First service;TIC\n"
        b";2026;Acme Ltd;11.222.333/0001-81;BR;Second service;TIC\n"
        b"N-1;2026;Acme Ltd;11222333000181;BR;Numbered;TIC\n"
        b"N-1;2026;Acme Ltd;11222333000181;BR;Numbered again;TIC\n"
    )
    batch = stage_csv(content, "twice.csv", admin)
    rows = list(batch.rows.order_by("row_number"))
    assert ImportRowStatus.INVALID not in (rows[0].status, rows[2].status)
    assert rows[1].status == rows[3].status == ImportRowStatus.INVALID
    assert (
        "Line 2 of this file already matches the same contract; keep one row per contract."
        in rows[1].messages
    )
    assert (
        "Line 4 of this file already matches the same contract; keep one row per contract."
        in rows[3].messages
    )

    supplier = Supplier.objects.create(legal_name="Acme Ltd", tax_id="11222333000181", tax_country="BR")
    for subject in ("First", "Second"):
        Contract.objects.create(number="", year=2026, object=subject, supplier=supplier, unit=unit)
    batch = stage_csv(IMPORT_HEADER + b"\n;2026;Acme Ltd;11222333000181;BR;Third;TIC\n", "u.csv", admin)
    row = batch.rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert (
        "Several contracts without a number match this supplier and year; "
        "number them on their pages before importing this row."
    ) in row.messages


@pytest.mark.django_db
def test_import_creates_an_unknown_unit_only_for_a_unit_administrator(unit, user_factory):
    from core.models import OrganizationUnit

    content = IMPORT_HEADER + b"\n1;2026;Supplier;;;Service;TYPO-UNIT\n"
    importer = user_factory(role=Role.CONTRACT_MANAGER, unit=None)
    row = stage_csv(content, "units.csv", importer).rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert "Unit TYPO-UNIT does not exist; ask a unit administrator to create it first." in row.messages

    batch = stage_csv(content + b"\n", "units-admin.csv", user_factory(role=Role.ADMIN))
    assert batch.rows.get().status != ImportRowStatus.INVALID
    confirm_import(batch)
    assert OrganizationUnit.objects.filter(code="TYPO-UNIT").exists()


@pytest.mark.django_db
def test_import_confirm_requeues_a_dead_import_job(client, unit, user_factory):
    from core.models import AuditEvent, BackgroundJob, JobStatus

    _stored_contract(unit)
    operator = user_factory(role=None)
    role = AccessRole.objects.create(code="IMPORT_OPERATOR", name="Import operator")
    role.capabilities.add(
        Capability.objects.get(pk="operation.contract-imports.read"),
        Capability.objects.get(pk="operation.contract-imports.import"),
    )
    RoleAssignment.objects.create(user=operator, role=role, unit=None)
    content = IMPORT_HEADER + b";end_date\nC-1;2026;Acme Ltd;11222333000181;BR;Support;TIC;2026-03-31\n"
    batch = stage_csv(content, "late.csv", operator)
    client.force_login(operator)
    url = reverse("management:import-confirm", args=[batch.pk])
    client.post(url)
    job = BackgroundJob.objects.get(job_type="contract.import_batch")
    BackgroundJob.objects.filter(pk=job.pk).update(status=JobStatus.DEAD, attempts=job.max_attempts)
    client.post(url)
    job.refresh_from_db()
    assert (
        job.status,
        job.attempts,
        BackgroundJob.objects.filter(job_type="contract.import_batch").count(),
    ) == (
        JobStatus.RETRY,
        0,
        1,
    )
    # Recorded like Jobs > Retry, and the API confirmation does the same.
    retries = AuditEvent.objects.filter(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk), actor=operator)
    assert retries.count() == 1
    BackgroundJob.objects.filter(pk=job.pk).update(status=JobStatus.DEAD, attempts=job.max_attempts)
    assert client.post(f"/api/v1/operation/imports/{batch.pk}/confirm/").status_code == 202
    job.refresh_from_db()
    assert (job.status, job.attempts, retries.count()) == (JobStatus.RETRY, 0, 2)
    # A job still in line is left as it is.
    client.post(url)
    assert retries.count() == 2


@pytest.mark.django_db
def test_import_size_limit_matches_the_upload_form_and_is_translated(user_factory):
    from governance.services.imports import ImportLimitExceeded

    admin = user_factory(role=Role.ADMIN)
    payload = b"number;supplier_name;object\n" + b"x" * (11 * 1024 * 1024)
    with pytest.raises(ValidationError) as refused:
        create_import_upload(payload, "big.csv", admin)
    assert not isinstance(refused.value, ImportLimitExceeded)
    with translation.override("pt-br"):
        with pytest.raises(ImportLimitExceeded) as limit:
            create_import_upload(payload + b"x" * (10 * 1024 * 1024), "bigger.csv", admin)
        expected = translation.gettext("The file must not exceed 20 MiB.")
    assert limit.value.messages == [expected] and expected != "The file must not exceed 20 MiB."


@pytest.mark.django_db
def test_import_matches_a_supplier_tax_identifier_typed_with_other_punctuation(unit, user_factory):
    from governance.models import Supplier

    stored = Supplier.objects.create(legal_name="Acme Ltd", tax_id="11.222.333/0001-81", tax_country="BR")
    Supplier.objects.create(
        legal_name="Blocked Co",
        tax_id="ab-77",
        tax_country="US",
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Sanctioned",
        sanction_reference="PROC-1",
    )
    admin = user_factory(role=Role.ADMIN)
    blocked = stage_csv(IMPORT_HEADER + b"\n32;2026;Blocked Co;AB 77;US;Obj;TIC\n", "blocked.csv", admin)
    row = blocked.rows.get()
    assert row.status == ImportRowStatus.INVALID
    assert "Blocked Co is blocked and cannot receive new contracts or awards." in row.messages
    batch = stage_csv(IMPORT_HEADER + b"\n31;2026;Acme Ltd;11222333000181;BR;Obj;TIC\n", "variant.csv", admin)
    row = batch.rows.get()
    assert row.status == ImportRowStatus.WARNING
    assert (
        "Matches supplier Acme Ltd, whose tax identifier is recorded as 11.222.333/0001-81." in row.messages
    )
    confirm_import(batch)
    assert Supplier.objects.count() == 2
    assert Contract.objects.get(number="31").supplier == stored


@pytest.mark.django_db
def test_import_confirmation_names_the_line_of_an_error_raised_while_saving(unit, user_factory, monkeypatch):
    from governance.models import ContractAssignment, ImportStatus

    content = IMPORT_HEADER + b";manager\nS-1;2026;Acme Ltd;11222333000181;BR;Support;TIC;Ann\n"
    batch = stage_csv(content, "save.csv", user_factory(role=Role.ADMIN))

    def refuse(*args, **kwargs):
        raise ValidationError({"name": "Refused while saving."})

    monkeypatch.setattr(ContractAssignment, "save", refuse)
    batch = confirm_import(batch)
    assert (batch.status, batch.error) == (ImportStatus.FAILED, "Line 2: Refused while saving.")
    assert not Contract.objects.exists()
