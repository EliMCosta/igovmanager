from __future__ import annotations

from .models import (
    CAPABILITY_METADATA,
    AccessRole,
    Capability,
    CapabilityCode,
    Role,
)

PROTECTED_ROLE_DEFINITIONS = {
    Role.ADMIN: ("Administrador", "Administração integral da aplicação.", set(CapabilityCode.values)),
    Role.GOVERNANCE_MANAGER: (
        "Gestor de governança",
        "Coordena estratégia, governança e a primeira linha de conformidade.",
        {
            CapabilityCode.GOVERNANCE_MANAGE,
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
            CapabilityCode.COMPLIANCE_VIEW,
            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            CapabilityCode.SCF_CATALOG_IMPORT,
        },
    ),
    Role.COMPLIANCE_MANAGER: (
        "Gestor de conformidade",
        "Atua como segunda linha e coordena auditorias externas e achados.",
        {
            CapabilityCode.COMPLIANCE_VIEW,
            CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
            CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
        },
    ),
    Role.SERVICE_ARCHITECT: (
        "Arquiteto de serviços",
        "Mantém o catálogo técnico, a topologia e análises operacionais.",
        {
            CapabilityCode.SERVICES_MANAGE,
            CapabilityCode.PROCESSES_MANAGE,
            CapabilityCode.TOPOLOGY_MANAGE,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
            CapabilityCode.CHANGES_MANAGE,
            CapabilityCode.CONTINUITY_MANAGE,
        },
    ),
    Role.CONTRACT_MANAGER: (
        "Gestor de contrato",
        "Administra fornecedores, contratos, fiscalizações e importações contratuais.",
        {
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
        },
    ),
    Role.CONTRACT_INSPECTOR: (
        "Fiscal de contrato",
        "Registra fiscalizações, instrumentos e medições contratuais.",
        {
            CapabilityCode.CONTRACTS_INSPECT,
            CapabilityCode.CONTRACTS_INSPECT_REVIEW,
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
        },
    ),
    Role.EDITOR: (
        "Editor",
        "Prepara conteúdo para publicação.",
        {CapabilityCode.PAGES_MANAGE, CapabilityCode.PUBLICATIONS_PREPARE},
    ),
    Role.PUBLISHER: (
        "Publicador",
        "Revisa, publica e retira conteúdo do portal.",
        {CapabilityCode.PUBLICATIONS_REVIEW},
    ),
    Role.AUDITOR: (
        "Auditor",
        "Consulta trilhas e evidências operacionais com independência da conformidade.",
        {
            CapabilityCode.CONTRACT_IMPORT_VIEW,
            CapabilityCode.JOBS_VIEW,
            CapabilityCode.AUDIT_VIEW,
            CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
            CapabilityCode.COMPLIANCE_ASSURANCE_READ,
        },
    ),
    Role.VIEWER: (
        "Leitor",
        "Consulta dados no escopo atribuído.",
        {CapabilityCode.COMPLIANCE_VIEW},
    ),
}


def ensure_access_catalog() -> None:
    Capability.objects.bulk_create(
        [
            Capability(
                code=code,
                name=CapabilityCode(code).label,
                category=category,
                description=description,
            )
            for code, (category, description) in CAPABILITY_METADATA.items()
        ],
        ignore_conflicts=True,
    )
    AccessRole.objects.bulk_create(
        [
            AccessRole(
                code=code,
                name=name,
                description=description,
                active=True,
                protected=True,
            )
            for code, (name, description, _) in PROTECTED_ROLE_DEFINITIONS.items()
        ],
        ignore_conflicts=True,
    )
    through = AccessRole.capabilities.through
    through.objects.bulk_create(
        [
            through(accessrole_id=role_code, capability_id=capability_code)
            for role_code, (_, _, capabilities) in PROTECTED_ROLE_DEFINITIONS.items()
            for capability_code in capabilities
        ],
        ignore_conflicts=True,
    )
