"""Fictional contracts imported through the same CSV workflow used by testers."""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from decimal import Decimal

from core.localization import locale_snapshot
from governance.models import (
    BudgetAppropriation,
    Contract,
    ContractAssignmentRole,
    ContractObligation,
    ExportFormat,
    FinancialEntry,
    FinancialEntryType,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    Supplier,
    SupplierStatus,
    TopologyEdge,
)
from governance.services.exports import generate_export, request_export
from tests.support.testbed_data._shared import SyntheticContext, _cnpj


def _seed_contracts(context: SyntheticContext):
    from tests.support.testbed_data import import_demo_contracts

    today = context.today
    elena, joao = context.users["elena.contratos"], context.users["fabio.fiscal"]
    suppliers = (
        ("cloud", "[DEMO] Nuvem Aurora S.A. — Fictícia", "910000010001"),
        ("support", "[DEMO] Suporte Horizonte Ltda. — Fictícia", "910000020001"),
        ("conflict", "[DEMO] Conectividade Boreal Ltda. — Fictícia", "910000030001"),
    )
    for key, name, root in suppliers:
        context.suppliers[key] = Supplier.objects.create(
            legal_name=name,
            trade_name=name,
            tax_id=_cnpj(root),
            tax_country="BR",
            category=context.references[(ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM")],
            service_contact=f"atendimento.{key}@example.invalid",
            status=SupplierStatus.ACTIVE,
            notes="Fornecedor inteiramente fictício. Identificador apenas para validar o formato de importação.",
        )
    definitions = (
        (
            "normal",
            "DEMO-001",
            "cloud",
            "NORMAL",
            "EXECUTION",
            -380,
            -16,
            "2400000.00",
            "Hospedagem e continuidade do Portal de Atendimento Digital",
            "TIC",
        ),
        (
            "renewing",
            "DEMO-002",
            "support",
            "RENEWING",
            "EXECUTION",
            -280,
            75,
            "780000.00",
            "Sustentação dos serviços e desenvolvimento do iGovManager",
            "TIC",
        ),
        (
            "conflict",
            "DEMO-003",
            "conflict",
            "NEW_PROCUREMENT",
            "EXECUTION",
            -300,
            40,
            "350000.00",
            "Conectividade dos serviços digitais; fornecedor impedido após a contratação",
            "TIC",
        ),
        (
            "closed",
            "DEMO-004",
            "cloud",
            "CLOSED",
            "",  # the closed phase follows the status; the import refuses a CLOSED phase cell
            -760,
            -395,
            "180000.00",
            "Hospedagem da plataforma anterior, encerrada após migração",
            "ADM",
        ),
        (
            "planning",
            "DEMO-005",
            "support",
            "NORMAL",
            "PLANNING",
            90,
            455,
            "120000.00",
            "Planejamento da capacitação e transição do atendimento",
            "ADM",
        ),
        (
            "suspended",
            "DEMO-006",
            "support",
            "SUSPENDED",
            "EXECUTION",
            -180,
            185,
            "60000.00",
            "Suporte ao ambiente legado temporariamente suspenso",
            "ADM",
        ),
    )
    headers = [
        "number",
        "year",
        "supplier_name",
        "tax_id",
        "tax_country",
        "object",
        "unit",
        "status",
        "phase",
        "manager",
        "manager_registration",
        "technical_reviewer",
        "technical_reviewer_registration",
        "procurement_process",
        "payment_process",
        "start_date",
        "end_date",
        "value",
        "renewal_started",
        "addendum_1_start_date",
        "addendum_1_end_date",
        "addendum_1_value",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=headers, delimiter=";")
    writer.writeheader()
    for key, number, supplier_key, status, phase, start, end, value, subject, unit in definitions:
        supplier = context.suppliers[supplier_key]
        row = dict(
            number=number,
            year=(today + timedelta(days=start)).year,
            supplier_name=supplier.legal_name,
            tax_id=supplier.tax_id,
            tax_country="BR",
            object=f"[DEMO FICTÍCIA] {subject}",
            unit=unit,
            status=status,
            phase=phase,
            manager="Elena Contratos",
            manager_registration="DEMO-1005",
            technical_reviewer="Fábio Fiscal",
            technical_reviewer_registration="DEMO-1006",
            procurement_process=f"PROC-DEMO-{number}",
            payment_process=f"PAG-DEMO-{number}",
            start_date=(today + timedelta(days=start)).isoformat(),
            end_date=(today + timedelta(days=end)).isoformat(),
            value=value,
            renewal_started="TRUE" if key in {"renewing", "conflict"} else "FALSE",
        )
        if key == "normal":
            row.update(
                addendum_1_start_date=(today - timedelta(days=15)).isoformat(),
                addendum_1_end_date=(today + timedelta(days=350)).isoformat(),
                addendum_1_value="1200000.00",
            )
        writer.writerow(row)
    batch = import_demo_contracts(output.getvalue().encode(), "contratos-demo-ficticia.csv", elena)
    for definition in definitions:
        key, number = definition[:2]
        contract = Contract.objects.get(number=number)
        for assignment in contract.assignments.all():
            assignment.user = elena if assignment.role == ContractAssignmentRole.MANAGER else joao
            assignment.save(update_fields=["user", "updated_at"])
        for instrument in contract.instruments.all():
            instrument.signed_at = min(today - timedelta(days=1), instrument.start_date - timedelta(days=1))
            instrument.identifier = f"DEMO-{number}-{instrument.sequence}"
            instrument.save(update_fields=["signed_at", "identifier", "updated_at"])
        context.contracts[key] = contract
    if batch.summary.get("imported") != len(definitions):
        raise RuntimeError("Not all fictional contract rows were imported.")
    # A sanction after formalization illustrates why this contract needs replacement.
    blocked = context.suppliers["conflict"]
    blocked.status, blocked.sanction = "BLOCKED", "BARRED"
    blocked.sanction_reference = "DEMO-SANCTION-1"
    blocked.sanction_reason = "Sanção fictícia posterior à contratação; não admitir novos fornecimentos."
    blocked.save()
    normal = context.contracts["normal"]
    # Credit for new commitments; the historical entries below stay explicit exceptions.
    BudgetAppropriation.objects.create(
        fiscal_year=today.year,
        unit=normal.unit,
        code=f"DEMO-DOT-{today.year}",
        name="Dotação fictícia de serviços de TIC",
        funding_source="Tesouro (fictício)",
        expense_nature="3.3.90.40",
        initial_amount=Decimal("5000000.00"),
        notes="Dotação fictícia da demonstração.",
    )
    for kind, reference, offset, amount in (
        (FinancialEntryType.COMMITMENT, "DEMO-NE-001", -120, "1200000.00"),
        (FinancialEntryType.SETTLEMENT, "DEMO-NL-001", -30, "100000.00"),
        (FinancialEntryType.PAYMENT, "DEMO-OB-001", -30, "100000.00"),
    ):
        occurred = today + timedelta(days=offset)
        FinancialEntry.objects.create(
            contract=normal,
            entry_type=kind,
            reference=reference,
            occurred_on=occurred,
            amount=Decimal(amount),
            fiscal_year=occurred.year,
            process_reference="PROC-DEMO-FIN-001",
            notes="Lançamento fictício da demonstração.",
            budget_exception_reason="Demonstração fictícia sem dotação; referência PROC-DEMO-FIN-001.",
        )
    frequency = ReferenceValue.objects.get(kind=ReferenceValueKind.OBLIGATION_FREQUENCY, code="MONTHLY")
    for title, description, status, offset in (
        (
            "Relatório mensal de disponibilidade",
            "Apresentar a memória de cálculo e as interrupções do período.",
            "PENDING",
            -12,
        ),
        (
            "Plano de correção de vulnerabilidades",
            "Tratar os achados críticos no prazo contratual.",
            "NONCOMPLIANT",
            -5,
        ),
    ):
        ContractObligation.objects.create(
            contract=normal,
            title=title,
            description=description,
            owner=elena,
            frequency=frequency,
            due_date=today + timedelta(days=offset),
            status=status,
            penalty_terms="Glosa progressiva de acordo com a indisponibilidade.",
        )
    TopologyEdge.objects.create(
        source=context.services["cluster"].topology_node,
        target=normal.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    TopologyEdge.objects.create(
        source=normal.topology_node,
        target=context.suppliers["cloud"].topology_node,
        relation=RelationKind.PROVIDED_BY,
    )


def _seed_operations(context):
    export, _job = request_export(actor=context.users["elena.contratos"], format=ExportFormat.CSV)
    export.parameters["locale"] = locale_snapshot()
    export.save(update_fields=["parameters"])
    generate_export(export)
