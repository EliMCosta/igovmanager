from __future__ import annotations

import io
from datetime import date

import pytest
from django.urls import reverse
from openpyxl import Workbook

from core.models import Role
from governance.models import Contract, ExportFormat, ExportRequest, ImportRowStatus
from governance.services.exports import generate_export
from governance.services.imports import (
    confirm_import,
    create_import_upload,
    stage_import_batch,
    stage_workbook,
)


@pytest.fixture
def contract_workbook() -> tuple[bytes, str]:
    """Build the representative spreadsheet in memory so the suite is self-contained."""
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "DADOS"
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
    worksheet.append([])
    worksheet.append([])
    worksheet.append([])
    worksheet.append(headers)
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
        worksheet.append([row.get(header) for header in headers])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue(), "contratos-teste.xlsx"


@pytest.mark.django_db
def test_workbook_stages_and_imports_34_contracts(user_factory, contract_workbook):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    content, filename = contract_workbook
    batch = stage_workbook(content, filename, user)
    assert batch.summary == {"rows": 34, "VALID": 30, "WARNING": 4, "INVALID": 0}
    assert not batch.rows.filter(status=ImportRowStatus.INVALID).exists()
    confirm_import(batch)
    assert Contract.objects.count() == 34
    assert batch.rows.filter(status=ImportRowStatus.IMPORTED).count() == 34
    assert sum(contract.instruments.count() for contract in Contract.objects.all()) > 34


@pytest.mark.django_db
def test_uploaded_workbook_is_staged_asynchronously_and_raw_content_is_removed(
    user_factory, contract_workbook
):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    content, filename = contract_workbook
    batch = create_import_upload(content, filename, user)
    assert batch.status == "UPLOADED"
    assert batch.source_content
    batch = stage_import_batch(batch)
    assert batch.status == "VALIDATED"
    assert batch.source_content is None
    assert batch.rows.count() == 34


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
    user = user_factory(role=Role.VIEWER)
    export = generate_export(ExportRequest.objects.create(requested_by=user, format=format))
    assert bytes(export.content).startswith(magic)
    assert export.status == "READY"
    assert export.expires_at is not None


@pytest.mark.django_db
def test_unit_auditor_cannot_access_another_users_export(client, unit, user_factory):
    owner = user_factory(role=Role.VIEWER)
    auditor = user_factory(role=Role.AUDITOR, unit=unit)
    export = generate_export(ExportRequest.objects.create(requested_by=owner, format=ExportFormat.CSV))
    client.force_login(auditor)

    assert client.get(reverse("management:export-detail", args=[export.pk])).status_code == 403
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 403
