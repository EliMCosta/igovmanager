from __future__ import annotations

from django.utils.translation import gettext, gettext_lazy

from .models import (
    CAPABILITY_METADATA,
    CONFIGURATION_CAPABILITIES,
    AccessRole,
    Capability,
    CapabilityCode,
    Role,
)

CRUD_ACTIONS = ("read", "create", "update", "delete")
EXTRA_ACTIONS = (
    "execute",
    "approve",
    "publish",
    "import",
    "export",
    "assign",
    "reassign",
    "review",
)

LEGACY_ACTIONS = {
    "manage": (*CRUD_ACTIONS, "execute", "import", "export", "assign", "reassign"),
    "review": ("read", "review", "approve", "publish", "execute", "reassign"),
    "prepare": CRUD_ACTIONS,
    "contribute": ("read", "create", "update"),
    "approve": ("read", "approve"),
    "monitor": ("read", "update", "publish", "export"),
    "view": ("read",),
    "import": ("read", "import"),
    "retry": ("read", "execute"),
    "access": ("read",),
    "read": ("read",),
    # Task participants act on their own work; "update" would make them task managers.
    "participate": ("read", "create", "execute", "assign"),
}

LEGACY_CAPABILITY_ACTIONS = {
    CapabilityCode.FINANCIAL_EXECUTE: ("read", "create", "update"),
    CapabilityCode.FINANCIAL_PAY: ("read", "create", "update"),
    CapabilityCode.ACQUISITION_CATALOG_PUBLISH: ("read", "publish"),
    CapabilityCode.ACQUISITION_CATALOG_RECONCILE: ("read", "execute"),
    # These codes are already granular; their holder earns the action plus read.
    CapabilityCode.ACQUISITION_CONDITIONS: ("read", "update"),
    CapabilityCode.ACQUISITION_CONSUMPTION: ("read", "create"),
    CapabilityCode.ACQUISITION_REVERSALS: ("read", "create"),
    CapabilityCode.ACQUISITION_OPERATIONS: ("read", "update"),
    CapabilityCode.GOVERNANCE_MANAGE: (
        *CRUD_ACTIONS,
        "execute",
        "approve",
        "import",
        "export",
        "assign",
        "reassign",
        "review",
    ),
    CapabilityCode.COMPLIANCE_VIEW: ("read", "export"),
    CapabilityCode.COMPLIANCE_ASSURANCE_READ: ("read", "export"),
    CapabilityCode.SCF_CATALOG_TRANSLATIONS: ("read", "update"),
    CapabilityCode.PUBLICATIONS_REVIEW: (*LEGACY_ACTIONS["review"], "export"),
}


def granular_codes_for_capability(code: str) -> tuple[str, ...]:
    resource, legacy_action = code.rsplit(".", 1)
    # An explicit action outside the legacy table (e.g. ".execute") grants that action plus read.
    explicit = ("read", legacy_action) if legacy_action in (*CRUD_ACTIONS, *EXTRA_ACTIONS) else ("read",)
    actions = LEGACY_CAPABILITY_ACTIONS.get(code, LEGACY_ACTIONS.get(legacy_action, explicit))
    return tuple(f"{resource}.{action}" for action in actions)


RESOURCE_LABELS = {
    "governance.financial-execution": gettext_lazy("Financial execution"),
    "governance.payments": gettext_lazy("Payments"),
    "compliance": gettext_lazy("Compliance"),
    "compliance.assurance": gettext_lazy("Compliance assurance"),
    "compliance.catalog": gettext_lazy("Compliance catalog"),
    "compliance.catalog.translations": gettext_lazy("SCF catalog translations"),
    "compliance.external-audits": gettext_lazy("External audits"),
    "compliance.findings": gettext_lazy("Compliance findings"),
    "compliance.programs": gettext_lazy("Compliance programs"),
    "contracts.inspection": gettext_lazy("Contract inspection"),
    "contracts.records": gettext_lazy("Contracts"),
    "contracts.suppliers": gettext_lazy("Suppliers"),
    "governance.architecture": gettext_lazy("Enterprise architecture"),
    "governance.changes": gettext_lazy("Changes"),
    "governance.continuity": gettext_lazy("Continuity"),
    "governance.guiding_documents": gettext_lazy("Guiding documents"),
    "governance.indicators": gettext_lazy("Indicators"),
    "governance.planning": gettext_lazy("IT planning"),
    "governance.release_execution": gettext_lazy("Release execution"),
    "governance.release_reversals": gettext_lazy("Release reversals"),
    "governance.releases": gettext_lazy("Releases"),
    "governance.strategy": gettext_lazy("Governance and strategy"),
    "governance.supplier-evaluations": gettext_lazy("Supplier evaluations"),
    "governance.budget": gettext_lazy("Budget and finance"),
    "management.acquisition-catalogs": gettext_lazy("Acquisition catalogs"),
    "management.acquisition-conditions": gettext_lazy("Acquisition conditions"),
    "management.acquisition-consumption": gettext_lazy("Acquisition consumption"),
    "management.acquisition-operations": gettext_lazy("Acquisition operations"),
    "management.acquisition-reversals": gettext_lazy("Acquisition reversals"),
    "management.tasks": gettext_lazy("Tasks"),
    "operation.audit": gettext_lazy("Audit trail"),
    "operation.contract-imports": gettext_lazy("Contract imports"),
    "operation.jobs": gettext_lazy("Processing queue"),
    "operation.release_executors": gettext_lazy("Release executors"),
    "operation.synced-data": gettext_lazy("Synchronized data"),
    "portfolio.applications": gettext_lazy("Applications"),
    "portfolio.configuration_items": gettext_lazy("Configuration items"),
    "portfolio.management_portfolios": gettext_lazy("Management portfolios"),
    "portfolio.processes": gettext_lazy("Processes"),
    "portfolio.products": gettext_lazy("Products"),
    "portfolio.programs": gettext_lazy("Programs"),
    "portfolio.projects": gettext_lazy("Projects"),
    "portfolio.services": gettext_lazy("Services"),
    "portfolio.technical_documents": gettext_lazy("Technical documents"),
    "portfolio.topology": gettext_lazy("Topology"),
    "portfolio.versions": gettext_lazy("Catalog versions"),
    "publication.content": gettext_lazy("Publications"),
    "publication.pages": gettext_lazy("Organizational pages"),
    "settings.access-assignments": gettext_lazy("Access assignments"),
    "settings.access-catalog": gettext_lazy("Permission catalog"),
    "settings.access-roles": gettext_lazy("Access roles"),
    "settings.flows": gettext_lazy("Record flows"),
    "settings.integrations": gettext_lazy("Integrations"),
    "settings.reference-data": gettext_lazy("Reference data"),
    "settings.sod": gettext_lazy("Separation of duties"),
    "settings.units": gettext_lazy("Organizational units"),
    "settings.users": gettext_lazy("Users"),
}

ACTION_LABELS = {
    "read": gettext_lazy("Read"),
    "create": gettext_lazy("Create"),
    "update": gettext_lazy("Update"),
    "delete": gettext_lazy("Delete"),
    "execute": gettext_lazy("Execute"),
    "approve": gettext_lazy("Approve"),
    "publish": gettext_lazy("Publish"),
    "import": gettext_lazy("Import"),
    "export": gettext_lazy("Export"),
    "assign": gettext_lazy("Assign"),
    "reassign": gettext_lazy("Reassign"),
    "review": gettext_lazy("Review"),
}


def granular_capability_definitions() -> dict[str, tuple[str, str, str]]:
    """Build the stable action catalog from the application's resource catalog."""
    definitions: dict[str, tuple[str, str, str]] = {}
    for code, value in CAPABILITY_METADATA.items():
        category = value[0]
        resource, legacy_action = code.rsplit(".", 1)
        # The application owns the resource/action catalog.  Every operation
        # is represented by a stable granular row so the editor can distribute
        # it independently without changing the role model or API shape.
        actions = (*CRUD_ACTIONS, *EXTRA_ACTIONS)
        for action in actions:
            granular_code = f"{resource}.{action}"
            definitions.setdefault(
                granular_code,
                (
                    category,
                    f"{RESOURCE_LABELS[resource]} — {ACTION_LABELS[action]}",
                    gettext("Explicit permission from {value0} to {value1}.").format(
                        value0=ACTION_LABELS[action], value1=RESOURCE_LABELS[resource]
                    ),
                ),
            )
    return definitions


VIEWER_READ_CAPABILITIES = {
    f"{code.rsplit('.', 1)[0]}.read"
    for code, (category, *_metadata) in CAPABILITY_METADATA.items()
    if category
    in {
        "PORTFOLIO",
        "MANAGEMENT",
        "CONTRACTS",
        "GOVERNANCE",
        "PUBLICATION",
        "COMPLIANCE",
    }
    and code
    not in {
        # Financial resources are assigned explicitly; existing budget/contract
        # reading remains available through those resources' read permissions.
        CapabilityCode.FINANCIAL_EXECUTE,
        CapabilityCode.FINANCIAL_PAY,
        CapabilityCode.COMPLIANCE_ASSURANCE_READ,
        CapabilityCode.ARCHITECTURE_MANAGE,
        CapabilityCode.ARCHITECTURE_REVIEW,
    }
}

TASK_PARTICIPATION = "management.tasks.participate"

PROTECTED_ROLE_DEFINITIONS = {
    Role.ADMIN: (
        gettext_lazy("Administrator"),
        gettext_lazy("Manages access configuration; business roles are assigned separately."),
        set(CONFIGURATION_CAPABILITIES),
    ),
    Role.GOVERNANCE_MANAGER: (
        gettext_lazy("Governance manager"),
        gettext_lazy("Coordinate strategy, governance and the first line of compliance."),
        {
            CapabilityCode.ACQUISITION_CONDITIONS,
            CapabilityCode.ACQUISITION_CONSUMPTION,
            # Definitive acceptance; the combined receipt/acceptance was theirs before the split.
            "management.acquisition-consumption.approve",
            CapabilityCode.ACQUISITION_REVERSALS,
            CapabilityCode.ACQUISITION_OPERATIONS,
            CapabilityCode.ACQUISITION_CATALOG_READ,
            CapabilityCode.ACQUISITION_CATALOG_IMPORT,
            CapabilityCode.ACQUISITION_CATALOG_PUBLISH,
            CapabilityCode.ACQUISITION_CATALOG_RECONCILE,
            CapabilityCode.GOVERNANCE_MANAGE,
            CapabilityCode.PROCESSES_MANAGE,
            CapabilityCode.PROCESSES_REVIEW,
            CapabilityCode.PLANNING_MANAGE,
            CapabilityCode.PLANNING_CONTRIBUTE,
            CapabilityCode.PLANNING_APPROVE,
            CapabilityCode.PLANNING_MONITOR,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
            CapabilityCode.CHANGES_MANAGE,
            CapabilityCode.CHANGES_REVIEW,
            CapabilityCode.CONTINUITY_MANAGE,
            CapabilityCode.CONTINUITY_REVIEW,
            CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
            CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
            CapabilityCode.BUDGET_MANAGE,
            CapabilityCode.COMPLIANCE_VIEW,
            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            CapabilityCode.SCF_CATALOG_IMPORT,
            CapabilityCode.SCF_CATALOG_TRANSLATIONS,
            TASK_PARTICIPATION,
            "portfolio.projects.read",
            "portfolio.versions.manage",
            "portfolio.versions.review",
            "portfolio.technical_documents.manage",
            "portfolio.technical_documents.review",
            "governance.releases.manage",
            "governance.releases.review",
            "governance.release_execution.manage",
            "governance.release_execution.review",
            "governance.release_reversals.manage",
            "governance.release_reversals.review",
            # Stages pick an executor; configuring it stays with integration administration.
            "operation.release_executors.read",
        },
    ),
    Role.COMPLIANCE_MANAGER: (
        gettext_lazy("Compliance manager"),
        gettext_lazy("It acts as a second line and coordinates external audits and findings."),
        {
            CapabilityCode.COMPLIANCE_VIEW,
            CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
            CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            TASK_PARTICIPATION,
        },
    ),
    Role.COMPLIANCE_EXECUTOR: (
        gettext_lazy("Compliance executor"),
        gettext_lazy(
            "First line: runs the control assessments assigned to them and records evidence. "
            "Does not configure programs or campaigns."
        ),
        {
            CapabilityCode.COMPLIANCE_VIEW,
            "compliance.programs.execute",
            TASK_PARTICIPATION,
        },
    ),
    Role.SERVICE_ARCHITECT: (
        gettext_lazy("Service architect"),
        gettext_lazy("Maintains the technical catalog, topology and operational analysis."),
        {
            CapabilityCode.ARCHITECTURE_MANAGE,
            CapabilityCode.ARCHITECTURE_REVIEW,
            CapabilityCode.SERVICES_MANAGE,
            CapabilityCode.PRODUCTS_MANAGE,
            CapabilityCode.APPLICATIONS_MANAGE,
            CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
            CapabilityCode.PROCESSES_MANAGE,
            CapabilityCode.PROCESSES_REVIEW,
            "portfolio.versions.manage",
            "portfolio.technical_documents.manage",
            "governance.releases.manage",
            "governance.release_execution.manage",
            "operation.release_executors.read",
            CapabilityCode.TOPOLOGY_MANAGE,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
            CapabilityCode.CHANGES_MANAGE,
            CapabilityCode.CONTINUITY_MANAGE,
            TASK_PARTICIPATION,
        },
    ),
    Role.CONTRACT_MANAGER: (
        gettext_lazy("Contract manager"),
        gettext_lazy("Administers suppliers, contracts, execution monitoring and contractual imports."),
        {
            # Awarded lots bring their classified items onto the contract.
            CapabilityCode.ACQUISITION_CATALOG_READ,
            # The manager formalizes supply, reverses, operates and accepts what the reviewer received.
            CapabilityCode.ACQUISITION_CONDITIONS,
            CapabilityCode.ACQUISITION_REVERSALS,
            CapabilityCode.ACQUISITION_OPERATIONS,
            "management.acquisition-consumption.approve",
            CapabilityCode.SUPPLIERS_MANAGE,
            CapabilityCode.CONTRACTS_MANAGE,
            CapabilityCode.CONTRACTS_INSPECT,
            CapabilityCode.CONTRACTS_INSPECT_REVIEW,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
            CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
            CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
            CapabilityCode.CONTRACT_IMPORT_VIEW,
            CapabilityCode.CONTRACT_IMPORT_MANAGE,
            TASK_PARTICIPATION,
        },
    ),
    Role.CONTRACT_INSPECTOR: (
        gettext_lazy("Contract reviewer"),
        gettext_lazy("Registers monitoring records, instruments and contractual measurements."),
        {
            # The reviewer records the provisional receipt of contract items; accepting stays with the manager.
            CapabilityCode.ACQUISITION_CATALOG_READ,
            CapabilityCode.ACQUISITION_CONSUMPTION,
            CapabilityCode.CONTRACTS_INSPECT,
            CapabilityCode.CONTRACTS_INSPECT_REVIEW,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
            TASK_PARTICIPATION,
        },
    ),
    Role.PROJECT_MANAGER: (
        gettext_lazy("Project manager"),
        gettext_lazy("Coordinates projects, programs, management portfolios and tasks."),
        {
            CapabilityCode.PROJECTS_MANAGE,
            CapabilityCode.PROGRAMS_MANAGE,
            CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
            CapabilityCode.TASKS_MANAGE,
            "portfolio.products.read",
            "portfolio.services.read",
        },
    ),
    Role.BUDGET_MANAGER: (
        gettext_lazy("Budget manager"),
        gettext_lazy(
            "Manages IT appropriations and spending projections. Financial writing requires separate permissions."
        ),
        {
            CapabilityCode.BUDGET_MANAGE,
            "contracts.records.read",
            "contracts.suppliers.read",
            "contracts.inspection.read",
            # Reads the measurements of the monitoring records it settles (accepted amount, deductions).
            "governance.indicators.read",
            "governance.planning.read",
            TASK_PARTICIPATION,
        },
    ),
    Role.FINANCIAL_EXECUTOR: (
        gettext_lazy("Financial executor"),
        gettext_lazy("Records commitments, obligations and their reversals. Does not record payments."),
        {
            CapabilityCode.FINANCIAL_EXECUTE,
            "contracts.records.read",
            "contracts.inspection.read",
            "governance.budget.read",
        },
    ),
    Role.PAYMENT_OFFICER: (
        gettext_lazy("Payment officer"),
        gettext_lazy("Records payments and payment reversals. Does not record commitments or obligations."),
        {
            CapabilityCode.FINANCIAL_PAY,
            "contracts.records.read",
            "contracts.inspection.read",
            "governance.budget.read",
        },
    ),
    Role.EDITOR: (
        gettext_lazy("Editor"),
        gettext_lazy("Prepares content for publication."),
        {CapabilityCode.PAGES_MANAGE, CapabilityCode.PUBLICATIONS_PREPARE, TASK_PARTICIPATION},
    ),
    Role.PUBLISHER: (
        gettext_lazy("Publisher"),
        gettext_lazy("Review, publish and remove content from the portal."),
        {CapabilityCode.PUBLICATIONS_REVIEW, TASK_PARTICIPATION},
    ),
    Role.AUDITOR: (
        gettext_lazy("Auditor"),
        gettext_lazy("Consultation trails and operational evidence with independence of compliance."),
        {
            CapabilityCode.CONTRACT_IMPORT_VIEW,
            CapabilityCode.JOBS_VIEW,
            CapabilityCode.AUDIT_VIEW,
            CapabilityCode.SYNCED_DATA_VIEW,
            CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
            CapabilityCode.COMPLIANCE_ASSURANCE_READ,
            # Auditors read the records they audit; reading changes nothing they assess.
            *VIEWER_READ_CAPABILITIES,
        },
    ),
    Role.VIEWER: (
        gettext_lazy("Reader"),
        gettext_lazy("Consult data in the assigned scope."),
        VIEWER_READ_CAPABILITIES,
    ),
}


def ensure_access_catalog() -> None:
    # Legacy capability identifiers remain accepted by the authorization
    # helpers as input aliases, but only granular rows are persisted in the
    # application-owned catalog after migration.
    catalog = granular_capability_definitions()
    Capability.objects.bulk_create(
        [
            Capability(
                code=code,
                name=CapabilityCode(code).label if code in CapabilityCode.values else name,
                category=category,
                description=description,
            )
            for code, value in catalog.items()
            for category, name, description in [
                value if len(value) == 3 else (value[0], CapabilityCode(code).label, value[1])
            ]
        ],
        ignore_conflicts=True,
    )
    existing_role_codes = set(AccessRole.objects.values_list("code", flat=True))
    new_roles = [
        AccessRole(
            code=code,
            name=name,
            description=description,
            active=True,
            protected=True,
        )
        for code, (name, description, _) in PROTECTED_ROLE_DEFINITIONS.items()
        if code not in existing_role_codes
    ]
    AccessRole.objects.bulk_create(
        new_roles,
        ignore_conflicts=True,
    )
    through = AccessRole.capabilities.through
    through.objects.bulk_create(
        [
            through(accessrole_id=role_code, capability_id=capability_code)
            for role_code, (_, _, capabilities) in PROTECTED_ROLE_DEFINITIONS.items()
            if role_code not in existing_role_codes
            for legacy_code in capabilities
            for capability_code in granular_codes_for_capability(legacy_code)
            if capability_code in catalog
        ],
        ignore_conflicts=True,
    )


# Original built-in labels identify untouched metadata in existing installations.
ORIGINAL_ROLE_LABELS = {
    "BUDGET_MANAGER": (
        "Budget and finance manager",
        "Manages IT appropriations, financial entries and spending projections.",
    ),
    "ADMIN": (
        "Administrador",
        "Administra a configuração de acesso; papéis de negócio são atribuídos separadamente.",
    ),
    "GOVERNANCE_MANAGER": (
        "Gestor de governança",
        "Coordena estratégia, governança e a primeira linha de conformidade.",
    ),
    "COMPLIANCE_MANAGER": (
        "Gestor de conformidade",
        "Atua como segunda linha e coordena auditorias externas e achados.",
    ),
    "SERVICE_ARCHITECT": (
        "Arquiteto de serviços",
        "Mantém o catálogo técnico, a topologia e análises operacionais.",
    ),
    "CONTRACT_MANAGER": (
        "Gestor de contrato",
        "Administra fornecedores, contratos, fiscalizações e importações contratuais.",
    ),
    "CONTRACT_INSPECTOR": (
        "Fiscal de contrato",
        "Registra fiscalizações, instrumentos e medições contratuais.",
    ),
    "PROJECT_MANAGER": ("Gestor de projeto", "Coordena projetos, programas, portfólios de gestão e tarefas."),
    "EDITOR": ("Editor", "Prepara conteúdo para publicação."),
    "PUBLISHER": ("Publicador", "Revisa, publica e retira conteúdo do portal."),
    "AUDITOR": ("Auditor", "Consulta trilhas e evidências operacionais com independência da conformidade."),
    "VIEWER": ("Leitor", "Consulta dados no escopo atribuído."),
}
