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
        ("ANO", "1899"),
        ("ANO", "2201"),
        ("ANO", "99999999999999999999"),
        ("Nº CONTRATO", "C" * 61),
        ("EMPRESA", "E" * 256),
        ("ÁREA DO GESTOR", "U" * 33),
        ("GESTOR", "G" * 181),
        ("MATRÍCULA GESTOR", "M" * 81),
        ("FISCAL", "F" * 181),
        ("MATRÍCULA DO FISCAL", "M" * 81),
        ("PROCESSO SEI CONTRATAÇÃO", "P" * 81),
        ("PROCESSO SEI PAGAMENTO", "P" * 81),
    ],
)
def test_import_validates_model_limits_before_confirmation(column, value, user_factory):
    raw = {
        "Nº CONTRATO": "1",
        "ANO": "2026",
        "EMPRESA": "Fornecedor",
        "CNPJ": "11222333000181",
        "OBJETO": "Serviço",
        "ÁREA DO GESTOR": "TIC",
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
    with pytest.raises(ValidationError, match="linhas inválidas"):
        confirm_import(batch)
    assert not Contract.objects.exists()


@pytest.mark.django_db
def test_import_reuses_unit_code_case_insensitively(unit, user_factory):
    from core.models import OrganizationUnit

    content = (
        "Nº CONTRATO;ANO;EMPRESA;CNPJ;OBJETO;ÁREA DO GESTOR\n1;2026;Fornecedor;11222333000181;Serviço;tic\n"
    ).encode()
    batch = stage_csv(content, "unit.csv", user_factory(role=Role.ADMIN))
    confirm_import(batch)
    assert Contract.objects.get().unit_id == unit.pk
    assert OrganizationUnit.objects.count() == 1


@pytest.mark.django_db
def test_export_distinguishes_zero_value_from_missing_value(unit, user_factory):
    from decimal import Decimal

    from governance.models import Supplier

    supplier = Supplier.objects.create(legal_name="Fornecedor")
    Contract.objects.create(
        number="ZERO",
        year=2026,
        object="Sem custo",
        unit=unit,
        supplier=supplier,
        current_value=Decimal("0.00"),
    )
    Contract.objects.create(
        number="UNKNOWN",
        year=2026,
        object="Valor pendente",
        unit=unit,
        supplier=supplier,
    )
    export = ExportRequest.objects.create(
        requested_by=user_factory(role=Role.CONTRACT_MANAGER), format=ExportFormat.CSV
    )
    generate_export(export)
    rows = {
        row["Contrato"]: row
        for row in csv.DictReader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";")
    }
    assert rows["ZERO/2026"]["Valor vigente"] == "0.00"
    assert rows["UNKNOWN/2026"]["Valor vigente"] == ""


@pytest.fixture
def contract_csv() -> tuple[bytes, str]:
    """Build the representative CSV in memory so the suite is self-contained."""
    headers = [
        "Nº CONTRATO",
        "ANO",
        "EMPRESA",
        "CNPJ",
        "OBJETO",
        "ÁREA DO GESTOR",
        "GESTOR",
        "MATRÍCULA GESTOR",
        "FISCAL",
        "MATRÍCULA DO FISCAL",
        "STATUS",
        "FASE DO CONTRATO",
        "PROCESSO SEI CONTRATAÇÃO",
        "PROCESSO SEI PAGAMENTO",
        "INICIADO",
        "INICIAL",
        "FINAL",
        "VALOR ORIGINAL",
        "INICIAL 1º",
        "FINAL 1º",
        "VALOR 1º",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=headers, delimiter=";", lineterminator="\n")
    writer.writeheader()
    for index in range(1, 35):
        row = {
            "Nº CONTRATO": str(index),
            "ANO": 2026,
            "EMPRESA": "Fornecedor Exemplo S.A.",
            "CNPJ": "11222333000181",
            "OBJETO": f"Serviço continuado {index}",
            "ÁREA DO GESTOR": "TIC",
            "GESTOR": "Gestora Exemplo" if index <= 30 else "",
            "MATRÍCULA GESTOR": "1001",
            "FISCAL": "Fiscal Exemplo",
            "MATRÍCULA DO FISCAL": "2001",
            "STATUS": "ANDAMENTO NORMAL",
            "FASE DO CONTRATO": "EXECUÇÃO",
            "PROCESSO SEI CONTRATAÇÃO": f"00001.{index:06d}/2026-00",
            "PROCESSO SEI PAGAMENTO": f"00002.{index:06d}/2026-00",
            "INICIADO": "NÃO",
            "INICIAL": date(2026, 1, 1),
            "FINAL": date(2026, 12, 31),
            "VALOR ORIGINAL": 100_000 + index,
        }
        if index == 1:
            row.update(
                {
                    "INICIAL 1º": date(2027, 1, 1),
                    "FINAL 1º": date(2027, 12, 31),
                    "VALOR 1º": 110_000,
                }
            )
        writer.writerow(row)
    return b"\xef\xbb\xbf" + output.getvalue().encode(), "contratos-teste.csv"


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
    csv_form = ImportUploadForm(
        files={"file": SimpleUploadedFile("contratos.csv", "Nº CONTRATO;ANO".encode())}
    )
    xlsx_form = ImportUploadForm(files={"file": SimpleUploadedFile("contratos.xlsx", b"PK")})

    assert csv_form.is_valid()
    assert not xlsx_form.is_valid()
    assert "formato CSV" in xlsx_form.errors["file"][0]


@pytest.mark.django_db
def test_contract_import_api_accepts_csv_and_rejects_xlsx(client, user_factory, contract_csv):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    client.force_login(user)

    rejected = client.post(
        "/api/v1/importacoes/upload/",
        {"file": SimpleUploadedFile("contratos.xlsx", b"PK")},
    )
    content, filename = contract_csv
    accepted = client.post(
        "/api/v1/importacoes/upload/",
        {"file": SimpleUploadedFile(filename, content, content_type="text/csv")},
    )

    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "Envie o campo file com um arquivo CSV."
    assert accepted.status_code == 202
    assert accepted.json()["batch"]["original_name"] == filename


@pytest.mark.django_db
def test_contract_import_manager_can_read_batches_without_separate_view_capability(client, user_factory):
    role = AccessRole.objects.create(
        code="CONTRACT_IMPORT_OPERATOR",
        name="Operador de importações contratuais",
    )
    role.capabilities.add(
        Capability.objects.get(pk="operation.contract-imports.read"),
        Capability.objects.get(pk="operation.contract-imports.import"),
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    batch = ImportBatch.objects.create(
        original_name="contratos-operador.csv",
        source_hash="3" * 64,
        source_content=b"contract upload",
        uploaded_by=user,
        summary={"rows": 1},
    )
    client.force_login(user)

    assert client.get(reverse("management:import-list")).status_code == 200
    assert client.get(reverse("management:import-detail", args=[batch.pk])).status_code == 200
    assert client.get("/api/v1/importacoes/").status_code == 200
    assert client.get(f"/api/v1/importacoes/{batch.pk}/").status_code == 200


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

    listing = client.get(reverse("management:export-list"))
    assert listing.status_code == 403
    assert client.get(reverse("management:export-detail", args=[export.pk])).status_code == 403
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 403


@pytest.mark.django_db
def test_operation_import_list_centralizes_contract_and_scf_batches(client, user_factory):
    admin = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    contract_batch = ImportBatch.objects.create(
        original_name="contratos.csv",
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
    assert b"Contratos" in response.content
    assert b"Cat\xc3\xa1logo SCF" in response.content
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
    assert b"Opera\xc3\xa7\xc3\xa3o" in response.content
    assert b"Importa\xc3\xa7\xc3\xb5es" in response.content
    assert client.get("/gestao/conformidade/importacoes/").status_code == 404


def test_in_progress_import_statuses_are_not_styled_as_success():
    assert status_class("VALIDATING") == "info"
    assert status_class("PROCESSING") == "info"
