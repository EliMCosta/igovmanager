import csv
import io

import pytest

from tests.support.testbed import panel_to_import_csv

HEADER = [
    "Nº CONTRATO", "ANO", "STATUS", "FASE DO CONTRATO", "EMPRESA", "CNPJ", "OBJETO", "GESTOR",
    "ÁREA DO GESTOR", "INICIAL", "FINAL", "VALOR ORIGINAL", "INICIAL 1º", "FINAL 1º", "VALOR 1º", "INICIADO",
]  # fmt: skip
ROW = [
    "SEM", "2023", "NÃO IRÁ RENOVAR", "CONCLUÍDO", "Supplier", "83.476.911/0001-17", "Object", "S/INDICAÇÃO",
    "COINT", "1/3/2024", "2/15/2026", "R$ 4.120.000,00", "03/01/2026", "03/07/26", "", "SIM",
]  # fmt: skip


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8-sig"])
def test_panel_export_converts_to_import_template(encoding):
    source = "\r\n".join(["PREAMBLE;;", ";".join(HEADER), ";".join(ROW), ";" * 15]).encode(encoding)

    (row,) = csv.DictReader(io.StringIO(panel_to_import_csv(source).decode()), delimiter=";")

    assert row["number"] == "SEM"
    assert (row["status"], row["phase"]) == ("WILL_NOT_RENEW", "CLOSED")
    assert (row["start_date"], row["end_date"]) == ("2024-01-03", "2026-02-15")
    assert (row["addendum_1_start_date"], row["addendum_1_end_date"]) == ("2026-01-03", "2026-07-03")
    assert (row["value"], row["addendum_1_value"]) == ("4120000.00", "")
    assert (row["manager"], row["tax_country"], row["renewal_started"]) == ("", "BR", "TRUE")
