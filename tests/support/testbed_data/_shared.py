"""Constants, context and helpers shared by the synthetic data domain seeders."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import CommandError

from compliance.models import ControlCadence, SCFCatalogRelease
from core.models import OrganizationUnit
from governance.models import (
    Application,
    ConfigurationItem,
    Contract,
    GovernanceRisk,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTPlan,
    InstitutionalObjectiveVersion,
    ITProcess,
    PerformanceIndicator,
    PlanningCycle,
    Product,
    ReferenceValue,
    Service,
    Supplier,
)

DATASET_VERSION = "testbed-demo-v1"
DATASET_ACTION = "TESTBED_DEMO_LOADED"
DATASET_OBJECT_ID = "org-demo"
SEED_OPERATOR_USERNAME = "testbed.seed"
SEED_OPERATOR_ROLE = "TESTBED_SEED_OPERATOR"
CURRENT_PLANNING_CODE = "DEMO-PLAN-2026"


# Smoke scenarios defined from the backlog; the reference is not read or imported.
# Local cadence represents operational monitoring, not SCF catalog review.
SMOKE_CONTROLS = {
    "TPM-08": (
        "Revisão de serviços de terceiros",
        ControlCadence.QUARTERLY,
        "Revisar SLA, relatórios de serviço e pendências do fornecedor.",
        "Relatório do fornecedor e checklist de níveis de serviço.",
    ),
    "TPM-05": (
        "Requisitos contratuais de terceiros",
        ControlCadence.ANNUAL,
        "Revisar obrigações, níveis de serviço e matriz de responsabilidades na contratação e nas mudanças.",
        "Contrato aprovado, SLA e matriz de responsabilidades.",
    ),
    "PES-07.3": (
        "Energia de contingência",
        ControlCadence.MONTHLY,
        "Monitorar alarmes e testar nobreaks e gerador.",
        "Checklist do datacenter e registro dos testes de energia.",
    ),
    "IAC-19": (
        "Compartilhamento de credenciais",
        ControlCadence.QUARTERLY,
        "Revisar a custódia de segredos e individualizar contas compartilhadas.",
        "Inventário de credenciais e registro de permissões e rotação.",
    ),
    "IAC-16": (
        "Gestão de contas privilegiadas",
        ControlCadence.QUARTERLY,
        "Revisar contas, autenticação multifator e registros de acesso; revogar privilégios não justificados.",
        "Inventário com responsáveis, justificativas e amostra de registros.",
    ),
    "IAC-21": (
        "Privilégio mínimo",
        ControlCadence.QUARTERLY,
        "Conferir os perfis necessários às atividades e remover privilégios excedentes.",
        "Matriz de permissões, aprovações e registro de revogações.",
    ),
    "IAC-20": (
        "Aplicação do controle de acesso",
        ControlCadence.QUARTERLY,
        "Testar o acesso a arquivos e recursos com perfis distintos.",
        "Testes positivos e negativos e registro de revisão de permissões.",
    ),
    "VPM-01": (
        "Gestão de vulnerabilidades e correções",
        ControlCadence.MONTHLY,
        "Priorizar achados críticos e aplicar correções com backup e testes.",
        "Relatório fictício de vulnerabilidades e registro das correções.",
    ),
    "VPM-06": (
        "Varredura de vulnerabilidades",
        ControlCadence.MONTHLY,
        "Varrer sistemas, hardware e firmware e acompanhar a remediação.",
        "Inventário de cobertura e relatório fictício de varredura.",
    ),
    "TDA-06": (
        "Desenvolvimento seguro",
        ControlCadence.ON_DEMAND,
        "Revisar requisitos e arquitetura e executar testes de segurança antes da liberação.",
        "Revisão de código, testes automatizados e termo de aceite.",
    ),
}
INSTITUTIONAL_CONTROL_CODES = ("TPM-08", "TPM-05", "PES-07.3", "IAC-19")


def _smoke_controls(release):
    controls = {control.code: control for control in release.controls.filter(code__in=SMOKE_CONTROLS)}
    missing = SMOKE_CONTROLS.keys() - controls.keys()
    if missing:
        raise CommandError(f"Smoke-test controls missing from the SCF catalog: {', '.join(sorted(missing))}.")
    return controls


@dataclass(slots=True)
class SyntheticContext:
    today: date
    now: object
    units: dict[str, OrganizationUnit]
    users: dict[str, object]
    release: SCFCatalogRelease
    references: dict[tuple[str, str], ReferenceValue]
    services: dict[str, Service | Application | ConfigurationItem]
    processes: dict[str, ITProcess]
    suppliers: dict[str, Supplier]
    contracts: dict[str, Contract]
    product: Product | None = None
    risk: GovernanceRisk | None = None
    guiding_document: GuidingDocument | None = None
    institutional_plan_revision: GuidingDocumentRevision | None = None
    institutional_objective_version: InstitutionalObjectiveVersion | None = None
    indicator: PerformanceIndicator | None = None
    campaign: object | None = None
    planning_cycle: PlanningCycle | None = None
    planning_plan: ICTPlan | None = None

    @property
    def planning_start(self) -> date:
        return (self.today - timedelta(days=180)).replace(day=1)


def _checked(model, **values):
    item = model(**values)
    item.full_clean()
    item.save()
    return item


def _cnpj(root: str) -> str:
    digits = [int(value) for value in root]
    if len(digits) != 12:
        raise ValueError("The CNPJ base must contain 12 digits.")
    for weights in (
        (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
        (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
    ):
        remainder = sum(value * weight for value, weight in zip(digits, weights, strict=True)) % 11
        digits.append(0 if remainder < 2 else 11 - remainder)
    return "".join(str(value) for value in digits)


def _text_upload(name: str, content: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/plain")
