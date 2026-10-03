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

DATASET_VERSION = "2026.2-realistic-v13"
DATASET_ACTION = "ACCEPTANCE_SYNTHETIC_DATA_LOADED"
DATASET_OBJECT_ID = "local-realistic"
SEED_OPERATOR_USERNAME = "acceptance.seed"
SEED_OPERATOR_ROLE = "ACCEPTANCE_SEED_OPERATOR"
CURRENT_PLANNING_CODE = "ACE-PLAN-2026"
EXPECTED_SCF_SHA256 = "66516e01145554bbb1a6cf598a6bdd5ca428c6b20516515fcf253fdf239c5ef1"
EXPECTED_SCF_VERSION = "2026.2"
EXPECTED_SCF_SUMMARY = {
    "controls": 1534,
    "domains": 34,
    "external_sources": 252,
    "external_mappings": 69791,
    "profile_mappings": 2828,
    "risk_mappings": 44354,
    "threat_mappings": 33922,
    "erl_mappings": 796,
}


# Smoke scenarios defined from the backlog; the reference is not read or imported.
# Local cadence represents operational monitoring, not SCF catalog review.
SMOKE_CONTROLS = {
    "TPM-08": (
        "Third-party service review",
        ControlCadence.QUARTERLY,
        "Cloud Service Control SOP: monitor supplier SLA, service reports, and outstanding issues.",
        "Supplier report, SLA, service report, and colocation checklist; KRI: SLA breaches.",
    ),
    "TPM-05": (
        "Third-party contractual requirements",
        ControlCadence.ANNUAL,
        "Business Contract Alignment SOP: review the contract, SLA, and responsibility matrix at procurement and change.",
        "Approved contract, SLA, and RACI; KRI: outstanding supplier contractual issues.",
    ),
    "PES-07.3": (
        "Emergency power",
        ControlCadence.MONTHLY,
        "Periodic Datacenter Monitoring and Power Supply Incident SOPs: monitor alarms daily and test UPS/generator.",
        "Datacenter checklist, UPS/generator tests, and maintenance calendar; KRI: overdue maintenance.",
    ),
    "IAC-19": (
        "Credential sharing",
        ControlCadence.QUARTERLY,
        "IT Asset Key and Password Management SOP: review custody in Passbolt and rotate compromised credentials.",
        "Key/certificate inventory and Passbolt permissions; KRI: secrets without owners or reviews.",
    ),
    "IAC-16": (
        "Privileged account management",
        ControlCadence.QUARTERLY,
        "Privileged Access Management SOP: review accounts, MFA, and PAM/SIEM logs; revoke unauthorized access.",
        "Account inventory with MFA and quarterly PAM report; KRI: percentage of privileged accounts reviewed.",
    ),
    "IAC-21": (
        "Least privilege",
        ControlCadence.QUARTERLY,
        "Asset Access Management and Audit SOP: review least privilege and justify GIA/AD permissions.",
        "GIA/AD export with users, profiles, status, and approvals; KRI: percentage of access reviewed.",
    ),
    "IAC-20": (
        "Access control enforcement",
        ControlCadence.QUARTERLY,
        "Asset Access Management and Audit SOP: test file and NFS permissions and remove unauthorized access.",
        "Permission matrix, access tests, and SIEM logs; KRI: overdue revocations.",
    ),
    "VPM-01": (
        "Vulnerability and patch program",
        ControlCadence.MONTHLY,
        "Vulnerability Management and System Update Plan SOPs: prioritize critical findings and apply patches with backups and tests.",
        "OpenVAS/QRadar summary and tested GLPI remediation tickets; KRIs: critical findings past SLA and MTTR.",
    ),
    "VPM-06": (
        "Vulnerability scanning",
        ControlCadence.MONTHLY,
        "Vulnerability Management SOP: scan systems, hardware, and firmware and track remediation.",
        "OpenVAS report and Zabbix/firewall dashboard; KRIs: critical findings past SLA and availability.",
    ),
    "TDA-06": (
        "Secure software development",
        ControlCadence.ON_DEMAND,
        "Software Project Cybersecurity Review SOP: review requirements and architecture and validate SAST/DAST/pentests before release.",
        "Security assessment, SAST/DAST/pentest, and acceptance sign-off; KRI: approved releases and critical production findings.",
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
    item.save()
    item.full_clean()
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
