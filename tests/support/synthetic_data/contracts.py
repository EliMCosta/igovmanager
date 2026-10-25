"""Synthetic suppliers, contracts and contract spreadsheet operations."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractObligation,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    ExportFormat,
    ExportRequest,
    FinancialEntry,
    FinancialEntryType,
    InstrumentType,
    ObligationStatus,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    Supplier,
    SupplierSanction,
    SupplierStatus,
    TopologyEdge,
)
from governance.services.exports import generate_export
from governance.services.imports import confirm_import, stage_csv
from tests.support.synthetic_data._shared import SyntheticContext, _checked, _cnpj


def _seed_contracts(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    supplier_category = context.references[(ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM")]
    supplier_definitions = (
        ("cloud", "[ACE] Public Cloud S.A.", "Public Cloud", "123456780001", SupplierStatus.ACTIVE),
        (
            "support",
            "[ACE] Digital Support Ltd.",
            "Digital Support",
            "223456780001",
            SupplierStatus.ACTIVE,
        ),
        (
            "conflict",
            "[ACE] Supplier pending reconciliation",
            "External Reconciliation",
            "323456780001",
            SupplierStatus.BLOCKED,
        ),
    )
    for key, legal_name, trade_name, root, status in supplier_definitions:
        blocked = status == SupplierStatus.BLOCKED
        context.suppliers[key] = _checked(
            Supplier,
            legal_name=legal_name,
            trade_name=trade_name,
            tax_id=_cnpj(root),
            tax_country="BR",
            status=status,
            sanction=SupplierSanction.BARRED if blocked else "",
            sanction_reason="Synthetic sanction for the reconciliation scenario." if blocked else "",
            sanction_reference="SYN-SANCTION-1" if blocked else "",
            category=supplier_category,
            service_contact=f"atendimento.{key}@example.invalid",
            escalation_contact=f"gestao.{key}@example.invalid",
            notes="Synthetic record for navigation and integration reconciliation.",
        )
    start = date(context.today.year - 1, 1, 1)
    end = date(context.today.year + 1, 1, 1)
    definitions = (
        (
            "normal",
            "ACE-001",
            context.suppliers["cloud"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("2400000.00"),
            start,
            end,
        ),
        (
            "renewing",
            "ACE-002",
            context.suppliers["support"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("780000.00"),
            start,
            context.today + timedelta(days=75),
        ),
        (
            "conflict",
            "ACE-003",
            context.suppliers["conflict"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("350000.00"),
            start,
            context.today + timedelta(days=40),
        ),
        (
            "closed",
            "ACE-004",
            context.suppliers["cloud"],
            ContractStatus.CLOSED,
            ContractPhase.CLOSED,
            Decimal("180000.00"),
            date(context.today.year - 2, 1, 1),
            date(context.today.year - 1, 1, 1),
        ),
    )
    for key, number, supplier, status, phase, value, begins, finishes in definitions:
        renewing = key in {"renewing", "conflict"}
        contract = _checked(
            Contract,
            number=number,
            year=(begins - timedelta(days=15)).year,
            object=f"{number}: continuous ICT service provision for the acceptance scenario.",
            supplier=supplier,
            unit=tic,
            status=status,
            phase=phase,
            procurement_process=f"SEI-ACE-CONTRATACAO-{number}",
            payment_process=f"SEI-ACE-PAGAMENTO-{number}",
            document_url=f"https://sei.example.invalid/{number.lower()}",
            renewal_decision=ContractRenewalDecision.RENEW if renewing else ContractRenewalDecision.UNDECIDED,
            renewal_started_at=context.today - timedelta(days=20) if renewing else None,
            active=status != ContractStatus.CLOSED,
            notes="Entirely synthetic contract intended only for testing.",
        )
        _checked(
            ContractInstrument,
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL,
            sequence=0,
            identifier=f"ORIGINAL-{number}",
            start_date=begins,
            end_date=finishes,
            value=value,
            signed_at=begins - timedelta(days=15),
            document_url=f"https://sei.example.invalid/{number.lower()}/instrumento",
        )
        context.contracts[key] = Contract.objects.get(pk=contract.pk)
    for contract in context.contracts.values():
        ContractAssignment.objects.create(
            contract=contract,
            role=ContractAssignmentRole.MANAGER,
            name="Elena Contratos",
            registration="ACE-1005",
            user=elena,
        )
        ContractAssignment.objects.create(
            contract=contract,
            role=ContractAssignmentRole.INSPECTOR,
            name="João Multifuncão",
            registration="ACE-1010",
            user=joao,
        )
    normal = context.contracts["normal"]
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.COMMITMENT,
        reference="ACE-NE-001",
        occurred_on=context.today - timedelta(days=120),
        amount=Decimal("1200000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        budget_exception_reason="Synthetic acceptance fixture without appropriation; SEI-ACE-FIN-001.",
        notes="Initial synthetic financial commitment.",
    )
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.SETTLEMENT,
        reference="ACE-NL-001",
        occurred_on=context.today - timedelta(days=30),
        amount=Decimal("100000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        budget_exception_reason="Synthetic acceptance fixture without appropriation; SEI-ACE-FIN-001.",
        notes="Synthetic monthly recognized obligation.",
    )
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.PAYMENT,
        reference="ACE-OB-001",
        occurred_on=context.today - timedelta(days=30),
        amount=Decimal("100000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        budget_exception_reason="Synthetic acceptance fixture without appropriation; SEI-ACE-FIN-001.",
        notes="Synthetic monthly payment.",
    )
    # Recurrence is keyed by the built-in codes (ContractObligation.RECURRENCE_MONTHS).
    frequency = ReferenceValue.objects.get(kind=ReferenceValueKind.OBLIGATION_FREQUENCY, code="MONTHLY")
    # Earlier loads created a duplicate "Monthly" under a local code that never recurred.
    legacy = ReferenceValue.objects.filter(kind=ReferenceValueKind.OBLIGATION_FREQUENCY, code="MENSAL")
    ContractObligation.objects.filter(frequency__in=legacy).update(frequency=frequency)
    legacy.update(active=False)
    ContractObligation.objects.create(
        contract=normal,
        title="Monthly availability report",
        description="Provide calculations and outages for the period.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=12),
        status=ObligationStatus.PENDING,
        penalty_terms="Progressive deduction based on unavailability.",
    )
    ContractObligation.objects.create(
        contract=normal,
        title="Vulnerability remediation plan",
        description="Address critical findings within the contractual deadline.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=5),
        status=ObligationStatus.NONCOMPLIANT,
        notes="Missed deadline to demonstrate the tracking workflow.",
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


def _seed_operations(context: SyntheticContext) -> None:
    elena = context.users["elena.contratos"]
    content = (
        "number;year;supplier_name;tax_id;tax_country;object;unit;status;phase;"
        "manager;manager_registration;technical_reviewer;technical_reviewer_registration;start_date;end_date;value\n"
        f"ACE-IMP-001;{context.today.year};[ACE] Imported supplier;{_cnpj('423456780001')};BR;"
        "Service imported through the acceptance spreadsheet;TIC;NORMAL;EXECUTION;"
        f"Elena Contratos;ACE-1005;João Multifuncão;ACE-1010;"
        f"{date(context.today.year, 1, 1).isoformat()};"
        f"{date(context.today.year + 1, 1, 1).isoformat()};125000.00\n"
    ).encode()
    batch = stage_csv(content, "acceptance-contracts.csv", elena)
    confirm_import(batch)
    export = ExportRequest.objects.create(
        requested_by=elena,
        format=ExportFormat.CSV,
        resource="CONTRACTS",
        parameters={"scenario": "acceptance"},
    )
    generate_export(export)
