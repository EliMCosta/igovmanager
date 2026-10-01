from __future__ import annotations

import csv
import io
from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from compliance.models import CatalogImportStatus, SCFCatalogImport
from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.forms import ImportUploadForm
from governance.models import Contract, ExportFormat, ExportRequest, ImportBatch, ImportRowStatus
from governance.services.exports import generate_export
from governance.services.imports import (
    confirm_import,
    create_import_upload,
    stage_csv,
    stage_import_batch,
)
from governance.templatetags.govtic import status_class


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
    assert rows["ZERO/2026"]["Current value"] == "R$0.00"
    assert rows["UNKNOWN/2026"]["Current value"] == "—"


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
def test_csv_stages_and_imports_34_contracts(user_factory, contract_csv):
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
        summary={"rows": 12},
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
    assert reverse("management:import-detail", args=[contract_batch.pk]).encode() in response.content
    assert reverse("management:scf-import-detail", args=[scf_batch.pk]).encode() in response.content
    assert reverse("management:import-upload").encode() in response.content
    assert reverse("management:scf-import-upload").encode() in response.content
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
def test_governance_manager_uses_operation_imports_only_for_scf(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    response = client.get(reverse("management:import-list"))

    assert response.status_code == 200
    assert reverse("management:scf-import-upload").encode() in response.content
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


@pytest.mark.django_db
def test_import_template_csv_header_matches_importer_and_example_row_validates(client, user_factory):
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

    FinancialEntry.objects.create(
        contract=contract,
        entry_type="COMMITMENT",
        amount=1,
        reference="NE-1",
        occurred_on=started,
        fiscal_year=2026,
    )
    batch = stage_csv(header + b"LC-1;2026;Supplier B;Service;TIC;\n", "d.csv", admin)
    with pytest.raises(ValidationError, match="supplier cannot change"):
        confirm_import(batch)


@pytest.mark.django_db
def test_contract_xlsx_opens_on_a_status_and_renewal_dashboard(user_factory, unit):
    import zipfile
    from datetime import timedelta

    from django.utils import timezone
    from openpyxl import load_workbook

    from governance.models import ContractInstrument, Supplier

    user = user_factory(role=Role.CONTRACT_MANAGER)
    supplier = Supplier.objects.create(legal_name="Supplier")
    dated = Contract.objects.create(number="DATED", year=2026, object="Dated", supplier=supplier, unit=unit)
    Contract.objects.create(number="UNDATED", year=2026, object="Undated", supplier=supplier, unit=unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=dated,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=10),
        value=1000,
    )

    export = generate_export(ExportRequest.objects.create(requested_by=user, format=ExportFormat.XLSX))
    workbook = load_workbook(io.BytesIO(bytes(export.content)))
    assert workbook.sheetnames == ["Dashboard", "Contracts"]
    sheet = workbook["Dashboard"]
    values = {row[0]: row[1:3] for row in sheet.iter_rows(values_only=True) if row and row[0]}
    assert values["Contracts"][0] == 2
    assert values["No date"] == (1, 0)
    assert values["Ends within 30 days"] == (1, 1000)
    assert values["Active"][0] == 2
    with zipfile.ZipFile(io.BytesIO(bytes(export.content))) as archive:
        assert sum(name.startswith("xl/charts/chart") for name in archive.namelist()) == 4
    assert workbook["Contracts"].max_row == 3
