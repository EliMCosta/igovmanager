from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from weasyprint import HTML

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    BaselineRevision,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    EvidenceArtifact,
    ExecutionMode,
    FindingActionStatus,
    FindingDeadlineKind,
    FindingSeverity,
    ProgramControl,
    ReportFormat,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    TestResult,
)
from compliance.services.catalog import (
    confirm_catalog_import,
    create_catalog_import,
    parse_scf_csv,
    stage_catalog_import,
)
from compliance.services.diligences import (
    close_diligence,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import create_action_evidence, create_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.programs import activate_baseline, rebuild_baseline_controls
from compliance.services.reports import generate_report
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.acceptance import GLPI_CONNECTION_NAME, require_acceptance_mode
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    Capability,
    CapabilityCode,
    OrganizationUnit,
    RoleAssignment,
)
from core.permissions import action_capability_candidates
from governance.models import (
    AcceptanceRecommendation,
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    ContractPhase,
    ContractStatus,
    Criticality,
    DecisionStatus,
    ExerciseOutcome,
    ExportFormat,
    ExportRequest,
    FinancialEntry,
    FinancialEntryType,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceRiskControl,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalPage,
    InstitutionalTheme,
    InstrumentType,
    ITProcess,
    Lifecycle,
    MeasurementState,
    ObjectiveStatus,
    ObligationStatus,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionUpdate,
    PlanningBudgetExecution,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningImprovement,
    PlanningIndicatorCommitment,
    PlanningManagementReview,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningPersonnelAction,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskResponse,
    PlanningRiskUpdate,
    PlanningScope,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    PlanningVisibility,
    Product,
    Publication,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
)
from governance.services.exports import generate_export
from governance.services.guiding_documents import (
    approve_revision,
    return_revision,
    save_revision_source,
    submit_revision,
)
from governance.services.imports import confirm_import, stage_csv
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    complete_continuity_exercise,
    decide_change,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    open_need_campaign,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    triage_need,
)
from governance.services.publication import (
    approve,
    prepare_draft,
    submit_for_review,
)
from governance.services.publication import (
    return_for_revision as return_publication,
)
from integrations.glpi import client_for, close_client
from integrations.jobs import process_webhook, sync_connection
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    SyncState,
    WebhookEvent,
    WebhookState,
)
from work.models import BacklogItem, PlanningActionProjectLink, Project, Sprint, Task, TaskOrigin
from work.project_models import TaskDependency
from work.project_services import create_baseline, save_dependency, save_resource
from work.scrum_services import save_scrum, scrum_action
from work.services import (
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    create_project,
    create_task,
    follow_task,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_task,
)

DATASET_VERSION = "2026.2-realistic-v12"
DATASET_ACTION = "ACCEPTANCE_SYNTHETIC_DATA_LOADED"
DATASET_OBJECT_ID = "local-realistic"
SEED_OPERATOR_USERNAME = "acceptance.seed"
SEED_OPERATOR_ROLE = "ACCEPTANCE_SEED_OPERATOR"
CURRENT_PLANNING_CODE = "ACE-PETIPDTI-2026"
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


# Cenários de smoke definidos a partir do backlog; não há leitura/importação da referência.
# A cadência local representa o monitoramento operacional, não a revisão do catálogo SCF.
SMOKE_CONTROLS = {
    "TPM-08": (
        "Revisão de serviços de terceiros",
        ControlCadence.QUARTERLY,
        "POP Uso Disciplinado e Controle de Serviços em Nuvem: fiscalizar SLA, RAC e pendências do fornecedor.",
        "Relatório do fornecedor, SLA/RAC e checklist de colocation; KRI: SLA descumprido.",
    ),
    "TPM-05": (
        "Requisitos contratuais de terceiros",
        ControlCadence.ANNUAL,
        "POP Alinhamento do Contrato ao Negócio: revisar contrato, SLA e matriz de responsabilidades na contratação e mudança.",
        "Contrato, SLA e RACI aprovados; KRI: pendências contratuais do fornecedor.",
    ),
    "PES-07.3": (
        "Energia de emergência",
        ControlCadence.MONTHLY,
        "POP Monitoramento Periódico do Datacenter e POP Incidente Fornecimento Elétrico: acompanhar alarmes diariamente e testar UPS/gerador.",
        "Checklist do datacenter, testes UPS/gerador e calendário de manutenção; KRI: manutenções atrasadas.",
    ),
    "IAC-19": (
        "Compartilhamento de credenciais",
        ControlCadence.QUARTERLY,
        "POP Gestão de Chaves e Senhas de Ativos de TI: revisar custódia no Passbolt e rotacionar credenciais comprometidas.",
        "Inventário de chaves/certificados e permissões do Passbolt; KRI: segredos sem dono ou revisão.",
    ),
    "IAC-16": (
        "Gestão de contas privilegiadas",
        ControlCadence.QUARTERLY,
        "POP Gestão de Usuários com Acesso Privilegiado: revisar contas, MFA e logs PAM/SIEM; revogar acessos indevidos.",
        "Inventário de contas com MFA e relatório trimestral PAM; KRI: percentual de privilegiados revisados.",
    ),
    "IAC-21": (
        "Privilégio mínimo",
        ControlCadence.QUARTERLY,
        "POP Gestão e Auditoria de Acessos a Ativos: revisar privilégios mínimos e justificar permissões GIA/AD.",
        "Export GIA/AD com usuário, perfil e status e aprovações; KRI: percentual de acessos revisados.",
    ),
    "IAC-20": (
        "Aplicação de controles de acesso",
        ControlCadence.QUARTERLY,
        "POP Gestão e Auditoria de Acessos a Ativos: testar permissões de arquivos e NFS e remover acessos indevidos.",
        "Matriz de permissões, testes de acesso e logs SIEM; KRI: revogações fora do prazo.",
    ),
    "VPM-01": (
        "Programa de vulnerabilidades e patches",
        ControlCadence.MONTHLY,
        "POP Gerenciamento de Vulnerabilidades e POP Plano de Atualização dos Sistemas: priorizar críticas e aplicar patches com backup e teste.",
        "Resumo OpenVAS/QRadar e tickets GLPI de correção com teste; KRIs: críticas fora do SLA e MTTR.",
    ),
    "VPM-06": (
        "Varredura de vulnerabilidades",
        ControlCadence.MONTHLY,
        "POP Gerenciamento de Vulnerabilidades: executar varreduras de sistemas, hardware e firmware e acompanhar correções.",
        "Relatório OpenVAS e dashboard Zabbix/firewall; KRIs: críticas fora do SLA e disponibilidade.",
    ),
    "TDA-06": (
        "Desenvolvimento seguro de software",
        ControlCadence.ON_DEMAND,
        "POP Revisão de Cibersegurança em Projetos de Software: revisar requisitos e arquitetura e validar SAST/DAST/pentest antes do release.",
        "Parecer de segurança, SAST/DAST/pentest e sign-off de homologação; KRI: releases aprovados e críticas em produção.",
    ),
}
INSTITUTIONAL_CONTROL_CODES = ("TPM-08", "TPM-05", "PES-07.3", "IAC-19")


def _smoke_controls(release):
    controls = {control.code: control for control in release.controls.filter(code__in=SMOKE_CONTROLS)}
    missing = SMOKE_CONTROLS.keys() - controls.keys()
    if missing:
        raise CommandError(f"Controles de smoke ausentes no catálogo SCF: {', '.join(sorted(missing))}.")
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
        raise ValueError("A raiz do CNPJ deve possuir 12 dígitos.")
    for weights in (
        (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
        (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
    ):
        remainder = sum(value * weight for value, weight in zip(digits, weights, strict=True)) % 11
        digits.append(0 if remainder < 2 else 11 - remainder)
    return "".join(str(value) for value in digits)


def _pdf_upload(name: str, *, title: str, content: str) -> SimpleUploadedFile:
    document = HTML(
        string=(
            '<html lang="pt-BR"><meta charset="utf-8">'
            "<style>@page { size: A4; margin: 25mm; } "
            "body { font-family: sans-serif; line-height: 1.5; }</style>"
            f"<h1>{escape(title)}</h1><p>Organização Pública de Demonstração</p>"
            f"<p>{escape(content)}</p>"
            "<footer>Documento de demonstração para aceitação — sem validade oficial.</footer></html>"
        )
    ).write_pdf()
    return SimpleUploadedFile(name, document, content_type="application/pdf")


def _text_upload(name: str, content: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/plain")


def _dataset_marker():
    return (
        AuditEvent.objects.filter(
            action=DATASET_ACTION,
            object_type="acceptance.dataset",
            object_id=DATASET_OBJECT_ID,
        )
        .order_by("-id")
        .first()
    )


def _domain_content_exists() -> bool:
    checks = (
        SCFCatalogImport.objects.exists,
        SCFCatalogRelease.objects.exists,
        Service.objects.exists,
        ITProcess.objects.exists,
        Supplier.objects.exists,
        Contract.objects.exists,
        ICTStrategicObjective.objects.exists,
        PlanningCycle.objects.exists,
        Publication.objects.exists,
        ComplianceProgram.objects.exists,
        ExternalMapping.objects.exists,
        WebhookEvent.objects.exists,
    )
    return any(check() for check in checks)


def _validate_scf(path: Path) -> bytes:
    if not path.is_file():
        raise CommandError(f"SCF_CSV_PATH não aponta para um arquivo regular: {path}")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise CommandError(f"Não foi possível ler o catálogo SCF: {path}") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != EXPECTED_SCF_SHA256:
        raise CommandError(
            "O arquivo SCF não corresponde à distribuição 2026.2 esperada: "
            f"sha256 esperado={EXPECTED_SCF_SHA256}, recebido={digest}."
        )
    parsed = parse_scf_csv(content)
    if parsed.version != EXPECTED_SCF_VERSION:
        raise CommandError(
            f"Versão SCF inesperada: esperado={EXPECTED_SCF_VERSION}, recebido={parsed.version}."
        )
    mismatches = {
        key: (expected, parsed.summary.get(key))
        for key, expected in EXPECTED_SCF_SUMMARY.items()
        if parsed.summary.get(key) != expected
    }
    if mismatches:
        raise CommandError(f"Totais estruturais inesperados no SCF 2026.2: {mismatches}.")
    return content


def _import_catalog(content: bytes, filename: str, actor) -> SCFCatalogRelease:
    batch = create_catalog_import(content, filename, actor)
    batch = stage_catalog_import(batch)
    if batch.status != CatalogImportStatus.VALIDATED:
        raise CommandError(f"O catálogo SCF não pôde ser validado: {batch.error}")
    release = confirm_catalog_import(batch)
    if release.version != EXPECTED_SCF_VERSION or release.source_hash != EXPECTED_SCF_SHA256:
        raise CommandError("A versão persistida do SCF não corresponde ao arquivo validado.")
    return release


def _ensure_seed_operator():
    """Create the explicit data role used by the acceptance data loader.

    The local Administrator is deliberately configuration-only.  The loader
    still needs an actor with the same business permissions it exercises, so
    it uses a dedicated, non-privileged fixture account instead of relying on
    an implicit administrator bypass.
    """
    user_model = get_user_model()
    operator, _ = user_model.objects.get_or_create(username=SEED_OPERATOR_USERNAME)
    operator.first_name = "Operador"
    operator.last_name = "Carga sintética"
    operator.email = "acceptance.seed@govtic.local"
    operator.is_active = True
    operator.is_staff = False
    operator.is_superuser = False
    operator.set_unusable_password()
    operator.save(
        update_fields=[
            "first_name",
            "last_name",
            "email",
            "is_active",
            "is_staff",
            "is_superuser",
            "password",
            "updated_at",
        ]
        if hasattr(operator, "updated_at")
        else ["first_name", "last_name", "email", "is_active", "is_staff", "is_superuser", "password"]
    )
    role, _ = AccessRole.objects.update_or_create(
        code=SEED_OPERATOR_ROLE,
        defaults={
            "name": "Operador de carga sintética",
            "description": "Papel técnico exclusivo do ambiente de aceite para carregar dados de demonstração.",
            "active": True,
            "protected": False,
        },
    )
    role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.update_or_create(
        user=operator,
        role=role,
        unit=None,
        defaults={"source": AssignmentSource.LOCAL},
    )
    return operator


def _seed_references() -> dict[tuple[str, str], ReferenceValue]:
    definitions = {
        (ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL"): "Serviços digitais",
        (ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO"): "Operação e sustentação",
        (ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO"): "Atendimento ao cidadão",
        (ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM"): "Computação em nuvem",
        (ReferenceValueKind.RISK_CATEGORY, "CIBER"): "Segurança cibernética",
        (ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE"): "Continuidade de serviços de TIC",
        (ReferenceValueKind.CHANGE_TYPE, "NORMAL"): "Mudança normal",
        (ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL"): "Percentual",
        (ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP"): "Alta disponibilidade",
        (ReferenceValueKind.EXERCISE_TYPE, "MESA"): "Exercício de mesa",
        (ReferenceValueKind.OBLIGATION_FREQUENCY, "MENSAL"): "Mensal",
    }
    result = {}
    for (kind, code), label in definitions.items():
        value, _ = ReferenceValue.objects.update_or_create(
            kind=kind,
            code=code,
            defaults={
                "label": label,
                "description": "Valor sintético do ambiente de aceite.",
                "sort_order": 10,
                "active": True,
            },
        )
        result[(kind, code)] = value
    return result


def _seed_portfolio(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    diego = context.users["diego.arquiteto"]
    category = context.references[(ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL")]
    capability = context.references[(ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO")]
    process_category = context.references[(ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO")]
    service_definitions = (
        (
            "cidadao",
            "Portal de Serviços ao Cidadão",
            ServiceType.BUSINESS,
            Criticality.CRITICAL,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "integracao",
            "Barramento de Integração",
            ServiceType.TECHNICAL,
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            8,
            2,
        ),
        (
            "protocolo",
            "Aplicação de Protocolo Digital",
            "APPLICATION",
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "cluster",
            "Cluster de Aplicação",
            "COMPONENT",
            Criticality.HIGH,
            Lifecycle.RETIRING,
            4,
            1,
        ),
    )
    for key, name, service_type, criticality, lifecycle, rto, rpo in service_definitions:
        model = {"APPLICATION": Application, "COMPONENT": ConfigurationItem}.get(service_type, Service)
        context.services[key] = _checked(
            model,
            name=name,
            slug=f"ace-{key}",
            **({"service_type": service_type} if model is Service else {}),
            description=f"Cenário sintético realista para {name.lower()}.",
            unit=tic,
            owner=diego,
            category=category,
            business_capability=capability,
            criticality=criticality,
            lifecycle=lifecycle,
            audience="Cidadãos, servidores e unidades administrativas",
            request_instructions="Solicite pelo catálogo institucional e acompanhe o protocolo.",
            request_url="https://servicos.example.invalid/solicitar",
            service_hours="24x7, com suporte assistido em horário comercial",
            availability_target=Decimal("99.90"),
            rto_hours=rto,
            rpo_hours=rpo,
            support_contact="central.tic@govtic.local",
        )
    context.product = _checked(
        Product,
        name="Portal de Serviços Digitais",
        description="Produto institucional para serviços digitais.",
        purpose="Simplificar solicitações e acompanhamento pelos cidadãos.",
        expected_results="Reduzir o tempo de atendimento e ampliar a utilização dos serviços digitais.",
        audience="Cidadãos e servidores",
        unit=tic,
        owner=context.users["katia.tic"],
        lifecycle=Lifecycle.ACTIVE,
    )
    product_role, _ = AccessRole.objects.get_or_create(
        code="ACE-PROD", defaults={"name": "Gestão de produtos de demonstração"}
    )
    product_role.capabilities.set(Capability.objects.filter(code__startswith="portfolio.products."))
    for user in (diego, context.users["katia.tic"], context.users[SEED_OPERATOR_USERNAME]):
        RoleAssignment.objects.get_or_create(user=user, role=product_role, unit=tic)
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.product.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.product.topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    parent = _checked(
        ITProcess,
        code="ACE-OPS",
        name="Gerenciar Operações de TIC",
        slug="ace-gerenciar-operacoes-tic",
        description="Processo ponta a ponta de operação dos serviços digitais.",
        purpose="Assegurar disponibilidade, capacidade e tratamento de eventos.",
        category=process_category,
        unit=tic,
        owner=diego,
        criticality=Criticality.CRITICAL,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Eventos, incidentes, requisições e mudanças aprovadas",
        outputs="Serviços restaurados, registros auditáveis e melhorias",
        document_url="https://processos.example.invalid/ace-ops",
        last_review=context.today - timedelta(days=400),
        next_review=context.today - timedelta(days=35),
        rto_hours=4,
        rpo_hours=1,
    )
    child = _checked(
        ITProcess,
        code="ACE-OPS-MON",
        name="Monitorar Serviços e Componentes",
        slug="ace-monitorar-servicos-componentes",
        description="Monitoramento de disponibilidade e desempenho.",
        purpose="Detectar degradações antes que afetem usuários.",
        category=process_category,
        unit=tic,
        owner=diego,
        parent=parent,
        criticality=Criticality.HIGH,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Telemetria e alertas",
        outputs="Eventos qualificados e acionamentos",
        next_review=context.today + timedelta(days=90),
        rto_hours=2,
        rpo_hours=1,
    )
    context.processes.update(parent=parent, monitoring=child)
    TopologyEdge.objects.create(
        source=parent.topology_node,
        target=context.services["cidadao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="O processo governa a operação do serviço de negócio.",
    )
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    TopologyEdge.objects.create(
        source=context.services["protocolo"].topology_node,
        target=context.services["integracao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.services["integracao"].topology_node,
        target=context.services["cluster"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )


def _seed_contracts(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    supplier_category = context.references[(ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM")]
    supplier_definitions = (
        ("cloud", "[ACE] Nuvem Pública S.A.", "Nuvem Pública", "123456780001", SupplierStatus.ACTIVE),
        (
            "support",
            "[ACE] Sustentação Digital Ltda.",
            "Sustentação Digital",
            "223456780001",
            SupplierStatus.ACTIVE,
        ),
        (
            "conflict",
            "[ACE] Fornecedor em conciliação",
            "Conciliação Externa",
            "323456780001",
            SupplierStatus.BLOCKED,
        ),
    )
    for key, legal_name, trade_name, root, status in supplier_definitions:
        context.suppliers[key] = _checked(
            Supplier,
            legal_name=legal_name,
            trade_name=trade_name,
            tax_id=_cnpj(root),
            tax_country="BR",
            status=status,
            category=supplier_category,
            service_contact=f"atendimento.{key}@example.invalid",
            escalation_contact=f"gestao.{key}@example.invalid",
            notes="Registro sintético para navegação e conciliação de integração.",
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
            ContractStatus.RENEWING,
            ContractPhase.EXECUTION,
            Decimal("780000.00"),
            start,
            context.today + timedelta(days=75),
        ),
        (
            "conflict",
            "ACE-003",
            context.suppliers["conflict"],
            ContractStatus.RENEWING,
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
        contract = _checked(
            Contract,
            number=number,
            year=(begins - timedelta(days=15)).year,
            object=f"{number}: prestação continuada de serviços de TIC para o cenário de aceite.",
            supplier=supplier,
            unit=tic,
            status=status,
            phase=phase,
            procurement_process=f"SEI-ACE-CONTRATACAO-{number}",
            payment_process=f"SEI-ACE-PAGAMENTO-{number}",
            document_url=f"https://sei.example.invalid/{number.lower()}",
            renewal_started_at=context.today - timedelta(days=20)
            if status == ContractStatus.RENEWING
            else None,
            active=status != ContractStatus.CLOSED,
            notes="Contrato integralmente sintético e destinado somente a testes.",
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
        notes="Empenho sintético inicial.",
    )
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.PAYMENT,
        reference="ACE-OB-001",
        occurred_on=context.today - timedelta(days=30),
        amount=Decimal("100000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        notes="Pagamento sintético de competência mensal.",
    )
    frequency = context.references[(ReferenceValueKind.OBLIGATION_FREQUENCY, "MENSAL")]
    ContractObligation.objects.create(
        contract=normal,
        title="Relatório mensal de disponibilidade",
        description="Apresentar memória de cálculo e indisponibilidades do período.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=12),
        status=ObligationStatus.PENDING,
        penalty_terms="Glosa progressiva conforme nível de indisponibilidade.",
    )
    ContractObligation.objects.create(
        contract=normal,
        title="Plano de correção de vulnerabilidades",
        description="Tratar achados críticos no prazo contratual.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=5),
        status=ObligationStatus.NONCOMPLIANT,
        notes="Prazo descumprido para destacar o fluxo de acompanhamento.",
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


def _seed_governance(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    GovernanceSettings.objects.update_or_create(
        singleton=1,
        defaults={
            "organization_name": "Organização Pública de Demonstração",
            "institutional_description": "Ambiente sintético completo para testes de aceitação GovTIC.",
            "start_renewal_days": 180,
            "urgent_renewal_days": 120,
            "alert_days": [180, 120, 90, 60, 30],
        },
    )
    body = _checked(
        GovernanceBody,
        code="CGTIC-ACE",
        name="Comitê de Governança de TIC — Aceite",
        unit=None,
        mandate="Priorizar investimentos, supervisionar riscos e aprovar diretrizes de TIC.",
        chair=bruno,
        active=True,
    )
    body.members.add(bruno, diego, admin, elena)
    GovernanceDecision.objects.create(
        reference="CGTIC-ACE-2026-01",
        title="Priorizar recuperação do portal de serviços",
        unit=tic,
        decision_body=body,
        decided_on=context.today - timedelta(days=60),
        decision="Executar plano de resiliência e acompanhar entregas mensalmente.",
        rationale="O serviço suporta jornadas críticas ao cidadão.",
        owner=bruno,
        due_date=context.today - timedelta(days=10),
        status=DecisionStatus.IN_PROGRESS,
        evidence_url="https://sei.example.invalid/decisoes/ace-01",
    )
    risk_category = context.references[(ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE")]
    context.risk = _checked(
        GovernanceRisk,
        code="ACE-RISK-01",
        title="Interrupção prolongada do portal digital",
        description="Falhas de energia no datacenter ou de serviços terceirizados podem interromper o portal digital.",
        category=risk_category,
        unit=tic,
        owner=bruno,
        probability=4,
        impact=5,
        residual_probability=3,
        residual_impact=4,
        response=RiskResponse.MITIGATE,
        treatment_plan="Revisar SLA e responsabilidades de terceiros (TPM-08/TPM-05), testar UPS/gerador e manter inspeções do datacenter (PES-07.3).",
        due_date=context.today - timedelta(days=15),
        next_review=context.today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )
    context.risk.services.add(context.services["cidadao"])
    context.risk.processes.add(context.processes["parent"])
    context.risk.contracts.add(context.contracts["normal"])

    controls = _smoke_controls(context.release)
    instrument = _checked(
        GuidingDocument,
        code="POL-SEG-ACE-01",
        kind=GuidingDocumentKind.POLICY,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = _checked(
        GuidingDocumentRevision,
        document=instrument,
        revision=1,
        title="Política de Segurança e Resiliência Digital",
        summary="Define responsabilidades e requisitos mínimos de proteção e continuidade.",
        issuer="Comitê de Governança de TIC",
        reference="RES-CGTIC-ACE-01",
        jurisdiction="Institucional",
        approval_body=body,
        published_on=context.today - timedelta(days=45),
        effective_from=context.today - timedelta(days=30),
        next_review=context.today + timedelta(days=335),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pol-seg-ace-01",
        created_by=bruno,
    )
    save_revision_source(revision, url=revision.url)
    revision.controls.set(controls.values())
    submit_revision(revision, bruno, admin)
    approve_revision(revision, admin)
    context.guiding_document = instrument

    institutional_plan = _checked(
        GuidingDocument,
        code="PEI-ACE-2026-2029",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    institutional_revision = _checked(
        GuidingDocumentRevision,
        document=institutional_plan,
        revision=1,
        title="Plano Estratégico Institucional 2026–2029",
        summary="Direciona os resultados institucionais que a TIC deve apoiar.",
        mission="Prover soluções que desenvolvam a organização com eficiência e transparência.",
        vision="Ser referência em gestão pública orientada a resultados digitais.",
        values="Integridade\nInovação\nTransparência\nEficiência",
        issuer="Administração superior",
        reference="PEI-ACE-2026-2029",
        jurisdiction="Institucional",
        approval_body=body,
        published_on=context.planning_start - timedelta(days=100),
        effective_from=context.planning_start - timedelta(days=90),
        effective_to=context.today + timedelta(days=4 * 365),
        next_review=context.today + timedelta(days=335),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pei-ace-2026-2029",
        created_by=bruno,
    )
    save_revision_source(institutional_revision, url=institutional_revision.url)
    society_theme = _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="SOCIEDADE",
        title="Sociedade e resultados institucionais",
        description="Perspectiva de resultados para a sociedade atendida.",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="PESSOAS-TI",
        title="Pessoas, inovação e tecnologia",
        description="Perspectiva de capacidades e tecnologia que sustentam a estratégia.",
        sort_order=20,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_objective = _checked(
        InstitutionalObjective,
        document=institutional_plan,
        code="OEI-01",
    )
    institutional_objective_version = _checked(
        InstitutionalObjectiveVersion,
        objective=institutional_objective,
        document_revision=institutional_revision,
        title="Elevar a continuidade e a confiança nos serviços institucionais",
        description="Assegurar serviços prioritários resilientes, seguros e orientados a valor.",
        expected_outcome="Serviços prioritários com disponibilidade e recuperação demonstradas.",
        theme=society_theme,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-ENTREGAS",
        name="Percentual de entregas estratégicas pactuadas realizadas",
        description="Entregas estratégicas realizadas sobre as pactuadas no exercício.",
        owner=bruno,
        institutional_objective=institutional_objective,
        unit_of_measure=context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL")],
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85.0000"),
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Entregas realizadas divididas pelas entregas pactuadas, em percentual.",
    )
    for offset, target in ((0, "85.0000"), (1, "90.0000"), (2, "95.0000")):
        _checked(
            InstitutionalIndicatorTarget,
            institutional_objective_version=institutional_objective_version,
            indicator=institutional_indicator,
            fiscal_year=context.today.year + offset,
            target_value=Decimal(target),
        )
    institutional_revision = submit_revision(institutional_revision, bruno, admin)
    institutional_revision = approve_revision(institutional_revision, admin)
    context.institutional_plan_revision = institutional_revision
    context.institutional_objective_version = institutional_objective_version

    returned_instrument = _checked(
        GuidingDocument,
        code="PAD-ARQ-ACE-02",
        kind=GuidingDocumentKind.STANDARD,
        unit=tic,
        owner=bruno,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    returned_revision = _checked(
        GuidingDocumentRevision,
        document=returned_instrument,
        revision=1,
        title="Padrão de Arquitetura de Integrações",
        summary="Padroniza APIs e eventos usados por serviços digitais.",
        issuer="Unidade de TIC",
        reference="PAD-ARQ-ACE-02",
        jurisdiction="TIC",
        approval_body=body,
        effective_from=context.today + timedelta(days=30),
        next_review=context.today + timedelta(days=365),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pad-arq-ace-02",
        created_by=bruno,
    )
    save_revision_source(returned_revision, url=returned_revision.url)
    returned_revision.controls.set([controls[code] for code in ("TDA-06", "IAC-20", "VPM-01")])
    submit_revision(returned_revision, bruno, admin)
    return_revision(returned_revision, admin, reason="Detalhar critérios de versionamento e rollback.")

    indicator_unit = context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL")]
    indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-DISP",
        name="Disponibilidade mensal do contrato de nuvem",
        description="Percentual de disponibilidade apurado no período de competência.",
        unit=tic,
        owner=diego,
        contract=context.contracts["normal"],
        unit_of_measure=indicator_unit,
        management_level="OPERATIONAL",
        nature="INPUT",
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Minutos disponíveis divididos pelos minutos previstos no mês.",
        deduction_rule="Glosa de R$ 500,00 para resultado na faixa de atenção.",
        weight=Decimal("100.00"),
    )
    context.indicator = indicator
    month_start = context.today.replace(day=1) - timedelta(days=1)
    month_start = month_start.replace(day=1)
    month_end = context.today.replace(day=1) - timedelta(days=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=month_start,
        period_end=month_end,
        actual_value=Decimal("99.7000"),
        deduction_amount=Decimal("500.00"),
        source_reference="MON-ACE-001",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-001",
        notes="Faixa de atenção causada por duas interrupções curtas.",
        measured_by=diego,
    )
    older_start = (month_start - timedelta(days=1)).replace(day=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        actual_value=Decimal("99.1000"),
        source_reference="MON-ACE-000",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-000",
        notes="Medição aguardando revisão da memória de cálculo.",
        measured_by=diego,
    )
    change_type = context.references[(ReferenceValueKind.CHANGE_TYPE, "NORMAL")]
    target = context.services["cluster"].topology_node
    approved_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-001",
        glpi_url="https://glpi.example.invalid/front/change.form.php?id=ace-001",
        title="Atualizar cluster de aplicação",
        description="Aplicar atualização de segurança com rolling update.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7),
        planned_end=context.now + timedelta(days=7, hours=3),
        likelihood=2,
    )
    approved_change.target_nodes.add(target)
    assess_change(approved_change, diego, bruno)
    decide_change(approved_change, bruno, approve=True, notes="Janela e rollback validados.")
    returned_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-002",
        title="Alterar rota do barramento",
        description="Redirecionar tráfego durante manutenção do provedor.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7, hours=1),
        planned_end=context.now + timedelta(days=7, hours=4),
        likelihood=3,
    )
    returned_change.target_nodes.add(target)
    assess_change(returned_change, diego, bruno)
    return_change(returned_change, bruno, reason="Detalhar comunicação aos usuários e teste pós-mudança.")

    strategy = context.references[(ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP")]
    approved_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-01",
        title="Recuperação do Portal de Serviços",
        service=context.services["cidadao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Indisponibilidade superior a quinze minutos ou perda da região primária.",
        recovery_procedure="Ativar região secundária, validar integrações e comunicar usuários.",
        dependencies="DNS, identidade, barramento de integração e banco de dados.",
        communication_plan="Acionar CGTIC, central de atendimento e comunicação institucional.",
        document_url="https://continuidade.example.invalid/ace-pcn-01",
        next_review=context.today + timedelta(days=180),
    )
    submit_continuity_plan(approved_plan, diego, bruno)
    approve_continuity_plan(approved_plan, bruno)
    _checked(
        ContinuityExercise,
        plan=approved_plan,
        exercise_type=context.references[(ReferenceValueKind.EXERCISE_TYPE, "MESA")],
        scheduled_for=context.today.replace(day=1) - timedelta(days=8),
        led_by=diego,
    )
    returned_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-02",
        title="Recuperação do Barramento de Integração",
        service=context.services["integracao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Falha simultânea dos nós de integração.",
        recovery_procedure="Restaurar configuração assinada e reprocessar filas.",
        communication_plan="Comunicar donos dos serviços integrados.",
        next_review=context.today + timedelta(days=120),
    )
    submit_continuity_plan(returned_plan, diego, bruno)
    return_continuity_plan(returned_plan, bruno, reason="Incluir dependências externas e ordem de retomada.")

    evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["cloud"],
        unit=tic,
        period_start=month_start,
        period_end=month_end,
        evaluator=elena,
        quality_score=4,
        timeliness_score=3,
        support_score=4,
        compliance_score=3,
        findings="Atraso pontual no relatório de capacidade.",
        action_plan="Automatizar a entrega e revisar responsáveis.",
        action_due=context.today + timedelta(days=45),
    )
    submit_supplier_evaluation(evaluation, elena, joao)
    approve_supplier_evaluation(evaluation, joao)
    returned_evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["support"],
        unit=tic,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        evaluator=elena,
        quality_score=3,
        timeliness_score=2,
        support_score=3,
        compliance_score=3,
        findings="Tempos de atendimento inconsistentes.",
        action_plan="Revisar escala de suporte.",
        action_due=context.today + timedelta(days=20),
    )
    submit_supplier_evaluation(returned_evaluation, elena, joao)
    return_supplier_evaluation(returned_evaluation, joao, reason="Quantificar reincidências por prioridade.")


def _seed_planning(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    katia = context.users["katia.tic"]
    approver = context.users[SEED_OPERATOR_USERNAME]
    decision_values = {
        "outcome": PlanningDecisionOutcome.APPROVED,
        "decided_on": context.planning_start - timedelta(days=1),
        "opinion": "Aprovado pelo colegiado.",
        "evidence_url": "https://sei.example.invalid/decisoes/planejamento-ace",
    }
    body = GovernanceBody.objects.get(code="CGTIC-ACE")
    template = PlanningTemplate.objects.get(code="SISP")
    contributor_role, _ = AccessRole.objects.update_or_create(
        code="PLANNING_CONTRIBUTOR",
        defaults={
            "name": "Colaborador de planejamento",
            "description": "Submete necessidades no escopo formal de um ciclo.",
            "active": True,
        },
    )
    contributor_role.capabilities.set(
        [
            Capability.objects.get(pk="governance.planning.read"),
            Capability.objects.get(pk="governance.planning.create"),
        ]
    )
    RoleAssignment.objects.update_or_create(
        user=katia,
        role=contributor_role,
        unit=context.units["TIC"],
        defaults={"source": AssignmentSource.LOCAL},
    )
    cycle = _checked(
        PlanningCycle,
        code=CURRENT_PLANNING_CODE,
        title="Planejamento de TIC 2026–2027",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=template,
        owner=bruno,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=bruno,
        monitoring_cadence=IndicatorPeriodicity.MONTHLY,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=bruno,
        role=PlanningTeamRole.COORDINATOR,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=katia,
        role=PlanningTeamRole.COLLABORATOR,
        unit=context.units["TIC"],
    )
    plan = _checked(
        ICTPlan,
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=CURRENT_PLANNING_CODE,
        title="PETI/PDTI 2026–2027",
    )
    foundation = _checked(
        PlanningFoundationRevision,
        cycle=cycle,
        revision=1,
        methodology=(
            "Processo participativo baseado no guia SISP, com oficinas, inventário de "
            "necessidades e priorização colegiada."
        ),
        organizational_strategies=(
            "Plano institucional, estratégia de governo digital e política de segurança."
        ),
        work_plan="Preparar, diagnosticar, planejar, deliberar e publicar o plano consolidado.",
        work_start=context.planning_start - timedelta(days=60),
        work_end=context.planning_start - timedelta(days=1),
        previous_plan_results="O plano anterior ampliou a disponibilidade dos serviços prioritários.",
        ict_organization="Unidade de TIC central com responsáveis por arquitetura e contratos.",
        execution_capacity="Equipe de infraestrutura disponível para executar a redundância priorizada.",
        created_by=bruno,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="SISP-PDTIC",
        title="Guia de PDTIC do SISP",
        description="Referência metodológica do processo de elaboração.",
        url=(
            "https://www.gov.br/governodigital/pt-br/estrategias-e-governanca-digital/"
            "sisp/guia-do-gestor/pdtic"
        ),
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="FOCO-VALOR",
        title="Entrega de valor público",
        description="Priorizar resultados mensuráveis para cidadãos e áreas usuárias.",
        source="Estratégia institucional",
    )
    PlanningGuidingDocument.objects.create(
        foundation=foundation,
        document_revision=context.institutional_plan_revision,
        visibility=PlanningVisibility.PUBLIC,
    )
    submit_work_plan(foundation, bruno, approver)
    foundation = decide_work_plan(
        foundation,
        approver,
        reference="CGTIC-ACE-TRABALHO",
        **{**decision_values, "decided_on": foundation.work_start + timedelta(days=5)},
    )
    criterion = _checked(
        PlanningPriorityCriterion,
        foundation=foundation,
        code="CONTINUIDADE",
        name="Continuidade dos serviços",
        description="Contribuição para a disponibilidade dos serviços prioritários.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Coleta de necessidades para 2026–2027",
        instructions="Descreva o problema, o resultado esperado e o alinhamento estratégico.",
        starts_on=context.planning_start - timedelta(days=45),
        ends_on=context.planning_start - timedelta(days=15),
        created_by=bruno,
    )
    # Replay the historical collection window without bypassing workflow validation.
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        open_need_campaign(campaign, bruno)
    need = PlanningNeed.objects.create(
        campaign=campaign,
        code="NEC-TIC-001",
        unit=context.units["TIC"],
        requester=katia,
        category=PlanningNeedCategory.INFRASTRUCTURE,
        title="Elevar a resiliência da plataforma de serviços",
        description="Reduzir pontos únicos de falha nos componentes críticos.",
        justification="Os exercícios de continuidade identificaram dependências frágeis.",
        expected_outcome="Serviços críticos com recuperação testada e mensurada.",
        alignment_rationale="Confiabilidade dos serviços digitais.",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=context.institutional_objective_version,
        rationale="A necessidade materializa a continuidade definida pelo OEI-01.",
        visibility=PlanningVisibility.PUBLIC,
    )
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        submit_need(need, katia)
    need = triage_need(need, bruno, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, bruno)
    score_need(need, bruno, {criterion.code: (5, "Serviço crítico ao cidadão.")})
    campaign = consolidate_need_campaign(campaign, bruno)
    submit_inventory(foundation, bruno, approver)
    foundation = decide_inventory(foundation, approver, reference="CGTIC-ACE-INVENTARIO", **decision_values)

    plan_revision = _checked(
        ICTPlanRevision,
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=context.planning_start,
        end_date=context.today + timedelta(days=185),
        next_review=context.today + timedelta(days=30),
        presentation="Planejamento consolidado orientado à confiabilidade dos serviços.",
        introduction="Revisão aprovada para manter o OETIC vigente no catálogo de aceite.",
        terms_and_abbreviations="TIC — Tecnologia da Informação e Comunicação.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=bruno,
    )
    objective = _checked(
        ICTStrategicObjective,
        code="ACE-OBJ-01",
        unit=context.units["TIC"],
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
    )
    GovernanceDecision.objects.filter(reference="CGTIC-ACE-2026-01").update(
        objective=objective,
    )
    objective_version = _checked(
        ICTStrategicObjectiveVersion,
        objective=objective,
        plan_revision=plan_revision,
        title="Elevar a confiabilidade dos serviços digitais",
        description="Reduzir interrupções e melhorar a experiência dos usuários.",
        target_description="Atingir disponibilidade consolidada de 99,9%.",
        start_date=plan_revision.start_date,
        target_date=plan_revision.end_date,
        owner=bruno,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    objective_version.services.add(context.services["cidadao"])
    objective_version.processes.add(context.processes["parent"])
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective_version,
        institutional_objective_version=context.institutional_objective_version,
        contribution="Aumentar a disponibilidade dos serviços prioritários ao cidadão.",
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    commitment = _checked(
        PlanningIndicatorCommitment,
        plan_revision=plan_revision,
        objective=objective_version,
        indicator=context.indicator,
        baseline_value=Decimal("99.7000"),
        target_value=Decimal("99.9000"),
        target_date=plan_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    goal = _checked(
        PlanningGoal,
        plan_revision=plan_revision,
        code="ACE-META-01",
        title="Garantir disponibilidade dos serviços prioritários",
        description="Eliminar pontos únicos de falha na plataforma de serviços.",
        target_description="Atingir disponibilidade de 99,9%.",
        target_date=plan_revision.end_date,
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(commitment)
    action = _checked(
        PlanningAction,
        plan_revision=plan_revision,
        goal=goal,
        code="ACE-ACAO-01",
        title="Implantar redundância na plataforma de serviços",
        description="Distribuir componentes críticos e testar a recuperação do portal.",
        owner=bruno,
        planned_start=plan_revision.start_date,
        planned_end=plan_revision.end_date,
        estimated_cost=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    action.needs.add(need)
    action.services.add(context.services["cidadao"])
    action.processes.add(context.processes["parent"])
    _checked(
        PlanningPersonnelAction,
        plan_revision=plan_revision,
        code="ACE-PESSOAL-01",
        title="Capacitar a equipe em recuperação de serviços",
        competency_gap="Operação de ambientes redundantes.",
        planned_response="Treinamento e exercício de recuperação da plataforma.",
        owner=bruno,
        due_date=context.today + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningBudgetItem,
        plan_revision=plan_revision,
        action=action,
        fiscal_year=(context.today.replace(day=1) - timedelta(days=1)).year,
        category="Infraestrutura",
        funding_source="Orçamento institucional",
        planned_amount=action.estimated_cost,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningCriticalSuccessFactor,
        plan_revision=plan_revision,
        title="Disponibilidade da equipe e dos recursos",
        description="Reservar capacidade técnica e orçamento para a implantação da redundância.",
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningRisk,
        plan_revision=plan_revision,
        action=action,
        code="ACE-RISCO-01",
        linked_risk=context.risk,
        title="Atraso na implantação da redundância",
        description="A indisponibilidade de componentes pode comprometer o cronograma.",
        probability=3,
        impact=4,
        response=PlanningRiskResponse.MITIGATE,
        treatment="Antecipar aquisições e testar os componentes antes da implantação.",
        owner=bruno,
        due_date=context.today + timedelta(days=90),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningNeedDisposition,
        plan_revision=plan_revision,
        need=need,
        state="INCLUDED",
        visibility=need.visibility,
    )
    from governance.models import PlanningAnnex, PlanningManagementCommitment

    annex = PlanningAnnex.objects.create(
        plan_revision=plan_revision,
        title="Plano de controles e continuidade",
        purpose="Avaliar controles internos e a recuperação dos serviços.",
    )
    action.annex = annex
    action.visibility = "INTERNAL"
    action.save()
    action.governance_risks.add(context.risk)
    PlanningManagementCommitment.objects.create(
        plan_revision=plan_revision,
        action=action,
        continuity_plan=ContinuityPlan.objects.get(code="ACE-PCN-01"),
        scope="Portal de Serviços",
        expected_result="Recuperação dentro de RTO/RPO",
        verification_method="Exercício de mesa e verificação das correções",
        resources="Equipe e orçamento previstos na ação",
    )
    cycle.refresh_from_db()
    plan.refresh_from_db()
    context.campaign = campaign
    context.planning_cycle = cycle
    context.planning_plan = plan


def _finish_governance_execution(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    approved_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    returned_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-000")
    month_start = approved_measurement.period_start
    older_start = returned_measurement.period_start
    submit_measurement(approved_measurement, diego, bruno)
    approve_measurement(approved_measurement, bruno)
    submit_measurement(returned_measurement, diego, bruno)
    return_measurement(returned_measurement, bruno, reason="Anexar os intervalos de manutenção autorizada.")
    review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        reference_month=month_start,
        prepared_by=elena,
        summary="Fiscalização mensal com disponibilidade em faixa de atenção.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        evidence_url="https://sei.example.invalid/fiscalizacao/ace-001",
    )
    review.measurements.add(approved_measurement)
    submit_contract_review(review, elena, joao)
    approve_contract_review(review, joao)
    returned_review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        reference_month=(older_start - timedelta(days=1)).replace(day=1),
        prepared_by=elena,
        summary="Fiscalização devolvida para complementação documental.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    submit_contract_review(returned_review, elena, joao)
    return_contract_review(returned_review, joao, reason="Incluir aceite formal da área usuária.")

    exercise = ContinuityExercise.objects.get(plan__code="ACE-PCN-01")
    complete_continuity_exercise(
        exercise,
        diego,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=context.today.replace(day=1) - timedelta(days=8),
        achieved_rto_hours=Decimal("5.50"),
        achieved_rpo_hours=Decimal("1.00"),
        findings="O acionamento do fornecedor excedeu o tempo esperado.",
        corrective_actions="Atualizar a árvore de contatos e repetir o teste.",
        action_due=context.today + timedelta(days=30),
    )
    context.risk.status = RiskStatus.TREATING
    context.risk.save()


def _seed_publications(context: SyntheticContext) -> None:
    editor = context.users["gina.editorial"]
    publisher = context.users["joao.multifuncao"]
    page = InstitutionalPage.objects.create(
        title="Como a governança de TIC funciona",
        slug="ace-como-funciona",
        summary="Visão prática dos papéis, decisões e ciclos de acompanhamento.",
        body="Este conteúdo sintético apresenta a jornada completa de governança, conformidade e publicação.",
        navigation_order=10,
        active=True,
    )
    resources = (
        context.services["cidadao"],
        context.processes["parent"],
        context.suppliers["cloud"],
        context.contracts["normal"],
        page,
        context.guiding_document,
        context.institutional_plan_revision.document,
        context.indicator,
    )
    for resource in resources:
        publication = prepare_draft(resource, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)

    draft_page = InstitutionalPage.objects.create(
        title="Rascunho da política de dados abertos",
        slug="ace-rascunho-dados-abertos",
        summary="Conteúdo em elaboração para demonstrar o estado de rascunho.",
        body="Este conteúdo sintético ainda está sendo preparado pela equipe editorial.",
        navigation_order=20,
        active=True,
    )
    prepare_draft(draft_page, editor)

    review_page = InstitutionalPage.objects.create(
        title="Agenda de governança do próximo trimestre",
        slug="ace-agenda-em-revisao",
        summary="Conteúdo aguardando a revisão de um publicador independente.",
        body="Agenda sintética submetida para revisão e ainda não publicada.",
        navigation_order=21,
        active=True,
    )
    review_publication = prepare_draft(review_page, editor)
    submit_for_review(review_publication, editor, publisher)

    returned_page = InstitutionalPage.objects.create(
        title="Orientações para fornecedores estratégicos",
        slug="ace-orientacoes-devolvidas",
        summary="Conteúdo devolvido para ajustes antes da publicação.",
        body="Orientação sintética que precisa explicitar responsáveis e prazos.",
        navigation_order=22,
        active=True,
    )
    returned_publication = prepare_draft(returned_page, editor)
    submit_for_review(returned_publication, editor, publisher)
    return_publication(
        returned_publication,
        publisher,
        reason="Explicitar responsáveis, prazos de resposta e canal de escalonamento.",
    )


def _configure_program_controls(
    baseline: BaselineRevision,
    *,
    owner,
    service: Service,
    process: ITProcess,
    contract: Contract,
    central_first: bool,
) -> list[ProgramControl]:
    items = rebuild_baseline_controls(baseline)
    for index, item in enumerate(items):
        item.owner = owner
        item.target_maturity = 3 if index else 4
        title, cadence, procedure, evidence = SMOKE_CONTROLS[item.control.code]
        item.cadence = cadence
        if item.inherited:
            item.execution_mode = ExecutionMode.CENTRAL
        elif central_first and index == 0:
            item.execution_mode = ExecutionMode.CENTRAL
        else:
            item.execution_mode = ExecutionMode.LOCAL
        item.local_title = title
        item.implementation_guidance = procedure
        item.save()
        item.services.add(service)
        item.processes.add(process)
        item.contracts.add(contract)
        test = ControlTest.objects.create(
            program_control=item,
            name="Verificar desenho e operação do controle",
            objective="Confirmar que o controle está definido e funciona no período.",
            procedure=procedure,
            expected_result=evidence,
            default_executor=owner,
            sort_order=index,
        )
        from compliance.services.procedures import draft_revision, review_revision, submit_revision

        author = get_user_model().objects.get(username="bruno.governanca")
        reviewer = get_user_model().objects.get(username="carla.conformidade")
        revision = draft_revision(test, author)
        submit_revision(revision, author, reviewer)
        review_revision(revision, reviewer, approve=True)
    return items


def _seed_compliance(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    carla = context.users["carla.conformidade"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    controls = _smoke_controls(context.release)
    institutional = _checked(
        ComplianceProgram,
        code="ACE-INSTITUCIONAL",
        name="Programa Institucional de Segurança e Conformidade",
        description="Baseline corporativo mínimo adotado pelas unidades.",
        unit=None,
    )
    institutional_baseline = _checked(
        BaselineRevision,
        program=institutional,
        release=context.release,
        revision=1,
        notes="Revisão institucional sintética baseada no SCF 2026.2.",
        created_by=bruno,
    )
    for code in INSTITUTIONAL_CONTROL_CODES:
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=institutional_baseline,
            control=control,
            rationale="Requisito institucional mínimo para os serviços críticos.",
        )
    _configure_program_controls(
        institutional_baseline,
        owner=bruno,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=True,
    )

    unit_program = _checked(
        ComplianceProgram,
        code="ACE-TIC",
        name="Programa de Conformidade da Unidade de TIC",
        description="Adoção local do baseline institucional com requisitos adicionais.",
        unit=context.units["TIC"],
        parent=institutional,
    )
    unit_baseline = _checked(
        BaselineRevision,
        program=unit_program,
        release=context.release,
        parent_revision=institutional_baseline,
        revision=1,
        notes="Adoção TIC com execução local e controle compensatório aprovado.",
        created_by=bruno,
    )
    for code in SMOKE_CONTROLS:
        if code in INSTITUTIONAL_CONTROL_CODES:
            continue
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=unit_baseline,
            control=control,
            rationale="Requisito adicional para o serviço digital crítico.",
        )
    unit_items = _configure_program_controls(
        unit_baseline,
        owner=diego,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=False,
    )
    rasci_control = next(item for item in unit_items if not item.inherited)
    for user, responsibility in (
        (context.users["katia.tic"], ResponsibilityKind.SUPPORTIVE),
        (bruno, ResponsibilityKind.CONSULTED),
        (carla, ResponsibilityKind.INFORMED),
    ):
        _checked(
            ControlResponsibility,
            program_control=rasci_control,
            user=user,
            responsibility=responsibility,
        )
    inherited = next(item for item in unit_items if item.control.code == "IAC-19")
    exception = _checked(
        ControlException,
        program_control=inherited,
        justification="Conta técnica legada ainda compartilha credencial sob custódia no Passbolt.",
        compensating_controls="Custódia restrita no Passbolt, logs de uso e rotação semanal até individualizar a conta.",
        valid_until=context.today + timedelta(days=90),
        requested_by=bruno,
    )
    decide_exception(exception, admin, approve=True, notes="Aprovada por prazo limitado com monitoramento.")
    from governance.models import PlanningManagementCommitment

    revision = context.planning_plan.revisions.get(state="DRAFT")
    planned_action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    for planned_baseline in (institutional_baseline, unit_baseline):
        PlanningManagementCommitment.objects.create(
            plan_revision=revision,
            action=planned_action,
            baseline=planned_baseline,
            scope="Serviços críticos institucionais e da unidade TIC",
            expected_result="Controles internos eficazes",
            verification_method="Campanhas internas e evidências verificadas",
            resources="Equipe e orçamento da ação planejada",
        )
    submit_plan_revision(revision, bruno, admin)
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Compromissos, anexos e avaliações internas aprovados.",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace",
        reference="CGTIC-ACE-PLANO",
    )
    context.planning_plan.refresh_from_db()
    context.planning_cycle.refresh_from_db()
    activate_baseline(institutional_baseline, bruno)
    activate_baseline(unit_baseline, bruno)
    risk_scenarios = ((context.risk, ("TPM-08", "TPM-05", "PES-07.3")),)
    access_risk = None
    for code, title, description, control_codes in (
        (
            "ACE-RISK-02",
            "Acesso indevido a sistemas e dados",
            "Privilégios excessivos e credenciais compartilhadas permitem acesso administrativo sem responsabilização.",
            ("IAC-16", "IAC-19", "IAC-20", "IAC-21"),
        ),
        (
            "ACE-RISK-03",
            "Exploração de vulnerabilidades em ativos de TIC",
            "Patches atrasados e falhas de hardware/firmware não detectadas permitem invasão dos serviços digitais.",
            ("VPM-01", "VPM-06"),
        ),
        (
            "ACE-RISK-04",
            "Disponibilização de software inseguro",
            "Releases sem revisão de segurança e testes automatizados expõem sistemas e dados a ataques.",
            ("TDA-06",),
        ),
    ):
        risk = _checked(
            GovernanceRisk,
            code=code,
            title=title,
            description=description,
            category=context.references[(ReferenceValueKind.RISK_CATEGORY, "CIBER")],
            unit=context.units["TIC"],
            owner=bruno,
            probability=4,
            impact=5,
            residual_probability=3,
            residual_impact=4,
            response=RiskResponse.MITIGATE,
            treatment_plan="\n".join(SMOKE_CONTROLS[code][2] for code in control_codes),
            due_date=context.today + timedelta(days=60),
            next_review=context.today + timedelta(days=30),
            status=RiskStatus.OPEN,
        )
        risk.services.add(context.services["cidadao"])
        risk.processes.add(context.processes["parent"])
        risk.contracts.add(context.contracts["normal"])
        risk_scenarios += ((risk, control_codes),)
        if code == "ACE-RISK-02":
            access_risk = risk
    active_items = list(unit_baseline.controls.select_related("baseline__program", "control"))
    for risk, codes in risk_scenarios:
        for item in active_items:
            if item.control.code in codes:
                _checked(GovernanceRiskControl, risk=risk, program_control=item, linked_by=bruno)
    selected = list(
        unit_baseline.controls.filter(control__code__in=("IAC-16", "IAC-21", "VPM-06")).select_related(
            "control", "owner"
        )
    )
    campaign = start_campaign(
        program=unit_program,
        name="Campanha trimestral de controles críticos",
        starts_on=context.today - timedelta(days=40),
        due_date=context.today - timedelta(days=7),
        actor=bruno,
        controls=selected,
        reviewer=carla,
    )
    context.campaign = campaign
    assessments = list(
        campaign.assessments.select_related("program_control__control").order_by(
            "program_control__control__code",
        )
    )
    approved_assessment = assessments[0]
    approved_assessment.result = ConformityResult.NONCONFORMING
    approved_assessment.actual_maturity = 1
    approved_assessment.justification = (
        "A amostra apresentou execução inconsistente e ausência de revisão formal."
    )
    approved_assessment.save()
    for run in approved_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Falha observada em uma das amostras selecionadas."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=approved_assessment,
        title="Registro da amostra de controle",
        description="Amostra sintética da revisão trimestral de contas privilegiadas (IAC-16).",
        upload=_text_upload(
            "evidencia-controle-ace.txt",
            "IAC-16 — inventário PAM sintético: 8 de 10 contas revisadas; 2 sem aprovação formal. MFA ativo em 10 contas. KRI: 80% revisadas.\n",
        ),
        erl_code=(
            approved_assessment.program_control.control.evidence_requests.values_list(
                "code", flat=True
            ).first()
            or ""
        ),
    )
    approved_assessment.risks.add(access_risk)
    submit_assessment(approved_assessment, diego)
    approve_assessment(approved_assessment, carla, notes="Resultado confirmado pela segunda linha.")

    returned_assessment = assessments[1]
    returned_assessment.result = ConformityResult.PARTIAL
    returned_assessment.actual_maturity = 2
    returned_assessment.justification = "Controle definido, porém sem cobertura integral da amostra."
    returned_assessment.save()
    for run in returned_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Evidência complementar necessária."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=returned_assessment,
        title="Checklist parcial do controle",
        upload=_text_upload(
            "checklist-parcial-ace.txt",
            "IAC-21 — export GIA/AD sintético: perfis registrados, mas justificativas de privilégio mínimo pendentes em 2 contas.\n",
        ),
    )
    returned_assessment.risks.add(access_risk)
    submit_assessment(returned_assessment, diego)
    return_assessment(
        returned_assessment, carla, "Complementar a amostra e justificar as exceções encontradas."
    )

    engagement = create_external_audit_engagement(
        program=unit_program,
        actor=carla,
        reference="AUD-EXT-ACE-01",
        title="Auditoria independente dos serviços digitais",
        audit_firm="Auditoria Externa de Demonstração",
        scope="Governança, segurança, continuidade e gestão de fornecedores.",
        starts_on=context.today - timedelta(days=90),
        expected_report_on=context.today - timedelta(days=20),
        notes="Registro sintético para exercitar o ciclo de auditoria externa.",
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-001",
        title="Comprovação de testes de continuidade",
        request_text="Encaminhar evidências e resultados dos exercícios executados.",
        received_on=context.today - timedelta(days=30),
        response_due_date=context.today - timedelta(days=10),
        owner=bruno,
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=carla,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Ofício de diligência",
        upload=_pdf_upload(
            "oficio-diligencia-ace.pdf",
            title="DIL-ACE-001 — Testes de continuidade",
            content=diligence.request_text,
        ),
    )
    extension = request_diligence_extension(
        diligence,
        bruno,
        requested_due_date=context.today + timedelta(days=10),
        justification="Consolidar evidências de múltiplos fornecedores.",
    )
    decide_diligence_extension(extension, carla, approve=True, notes="Prazo excepcional aprovado.")
    response = submit_diligence_response(
        diligence,
        bruno,
        response_text="Os exercícios foram executados e as ações corretivas estão em acompanhamento.",
    )
    review_diligence_response(response, carla, approve=True, notes="Resposta consistente com as evidências.")
    send_diligence_response(response, carla, delivery_reference="PROTOCOLO-ACE-DIL-001")
    close_diligence(diligence, carla, notes="Diligência respondida e aceita pelo auditor.")
    create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-002",
        title="Documentação de gestão de acessos",
        request_text="Apresentar revisão periódica de acessos privilegiados.",
        received_on=context.today - timedelta(days=20),
        response_due_date=context.today - timedelta(days=3),
        owner=bruno,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=carla,
        reference="REL-EXT-ACE-01",
        title="Relatório independente de controles de TIC",
        issued_on=context.today - timedelta(days=25),
        received_on=context.today - timedelta(days=22),
        response_due_date=context.today + timedelta(days=15),
        upload=_pdf_upload(
            "relatorio-auditoria-ace.pdf",
            title="REL-EXT-ACE-01 — Auditoria de TIC",
            content="A amostra identificou revisão incompleta de acessos privilegiados e varreduras de vulnerabilidades incompletas. Recomenda-se revisão trimestral dos privilégios e varreduras mensais com acompanhamento dos patches. Achados ACH-ACE-001 e ACH-ACE-002.",
        ),
        notes="Relatório PDF sintético armazenado na mídia privada.",
    )
    finding = create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-001",
        title="Revisão de acessos privilegiados incompleta",
        description="A amostra não demonstrou revisão tempestiva de todas as contas administrativas.",
        recommendation="Formalizar revisão trimestral e evidenciar aprovações.",
        severity=FindingSeverity.HIGH,
        owner=bruno,
        response_due_date=context.today + timedelta(days=15),
        remediation_due_date=context.today + timedelta(days=60),
    )
    finding.risk_disposition = "LINKED"
    finding.save(update_fields=["risk_disposition", "updated_at"])
    finding.risks.add(access_risk)
    action = create_finding_action(
        finding=finding,
        actor=bruno,
        title="Executar revisão extraordinária de acessos",
        description="Revisar contas, responsáveis e justificativas de privilégio.",
        owner=diego,
        due_date=context.today + timedelta(days=35),
    )
    deadline = request_deadline_extension(
        finding,
        bruno,
        kind=FindingDeadlineKind.RESPONSE,
        requested_due_date=context.today + timedelta(days=25),
        justification="Aguardar validação do jurídico sobre a resposta formal.",
    )
    decide_deadline_extension(deadline, carla, approve=True, notes="Prorrogação aprovada uma única vez.")
    transition_finding_action(action, diego, FindingActionStatus.IN_PROGRESS)
    create_action_evidence(
        actor=diego,
        action=action,
        title="Ata da revisão extraordinária de acessos",
        upload=_pdf_upload(
            "ata-revisao-acessos-ace.pdf",
            title="ACH-ACE-001 — Revisão extraordinária de acessos",
            content="Diego Arquiteto revisou as contas administrativas e suas justificativas com os responsáveis. Os acessos sem justificativa foram removidos. Bruno Governança consolidou a resposta e Carla Conformidade validou a amostra. A revisão trimestral passa a integrar a rotina de controle.",
        ),
    )
    transition_finding_action(
        action,
        diego,
        FindingActionStatus.COMPLETED,
        completion_notes="Todas as contas foram revisadas e os acessos sem justificativa removidos.",
    )
    formal_response = submit_finding_response(
        finding,
        bruno,
        response_text="A organização concluiu a revisão extraordinária e instituiu controle trimestral.",
    )
    review_finding_response(formal_response, carla, approve=True, notes="Resposta formal aprovada.")
    send_finding_response(formal_response, carla, delivery_reference="PROTOCOLO-ACE-ACH-001")
    create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-002",
        title="Varredura de vulnerabilidades incompleta",
        description="A varredura VPM-06 não cobre o firmware de todos os ativos críticos.",
        recommendation="Completar o inventário de varredura e acompanhar mensalmente correções pelo VPM-01.",
        severity=FindingSeverity.MEDIUM,
        owner=bruno,
        response_due_date=context.today - timedelta(days=4),
        remediation_due_date=context.today + timedelta(days=45),
    )
    report_request = ComplianceReport.objects.create(
        program=unit_program,
        campaign=campaign,
        format=ReportFormat.CSV,
        requested_by=carla,
    )
    generate_report(report_request)


def _seed_work(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    work_role, _ = AccessRole.objects.update_or_create(
        code="ACCEPTANCE_WORK_MANAGER",
        defaults={
            "name": "Gestor de execução do ambiente de aceite",
            "description": "Permite operar os projetos e tarefas sintéticos atribuídos.",
            "active": True,
            "protected": False,
        },
    )
    work_role.capabilities.set(
        Capability.objects.filter(code__startswith="portfolio.projects.")
        | Capability.objects.filter(code__startswith="management.tasks.")
    )
    for user in (bruno, diego, katia):
        RoleAssignment.objects.update_or_create(
            user=user,
            role=work_role,
            unit=None,
            defaults={"source": AssignmentSource.LOCAL},
        )
    action = PlanningAction.objects.get(code="ACE-ACAO-01")
    project = create_project(
        actor=admin,
        code="ACE-PRJ-01",
        products=[context.product],
        title="Redundância do Portal de Serviços",
        description="Executar a ação ACE-ACAO-01: redundância, recuperação e validação do portal.",
        manager=bruno,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(action=action, project=project, created_by=admin)
    for user in (diego, katia):
        add_project_member(actor=admin, project=project, user=user, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    project_delivery = update_task(
        actor=admin,
        task=project.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Ambiente redundante do portal",
        acceptance_criteria="Infraestrutura homologada, recuperação validada e transição concluída.",
    )
    infrastructure = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Implantação da infraestrutura redundante",
        position=1,
        description="Inventário, conectividade e replicação do ambiente do portal.",
        acceptance_criteria="Segundo nó disponível, replicação validada e inventário atualizado.",
    )
    validation = create_task(
        actor=admin,
        project=project,
        assignee=katia,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Homologação e transição para operação",
        position=2,
        description="Exercício de recuperação, aceite das áreas usuárias e passagem para sustentação.",
        acceptance_criteria="RTO/RPO do ACE-PCN-01 demonstrados e operação orientada sobre o rollback.",
    )
    recovery = create_task(
        actor=admin,
        project=project,
        assignee=diego,
        parent=project_delivery,
        structure_type="PACKAGE",
        title="Validação da recuperação",
        position=1,
        description="Preparar a janela e comprovar a recuperação do serviço.",
        acceptance_criteria="Ata do exercício com tempos medidos e validação das áreas usuárias.",
    )
    tasks = []
    scenarios = (
        (
            "Validar inventário de dependências do portal",
            diego,
            0,
            "done",
            "Inventário conferido com a topologia do catálogo.",
        ),
        (
            "Configurar replicação do cluster",
            diego,
            14,
            "start",
            "Configuração em homologação; falta validar o failover.",
        ),
        (
            "Liberar conectividade do segundo nó",
            katia,
            -3,
            "block",
            "Aguardando liberação de firewall pelo fornecedor de nuvem.",
        ),
        (
            "Validar janela de recuperação com as áreas usuárias",
            katia,
            7,
            "wait",
            "Aguardando confirmação da janela pelas áreas usuárias.",
        ),
        (
            "Repetir exercício de recuperação do portal",
            diego,
            30,
            "",
            "Repetir o exercício após corrigir o acionamento do fornecedor; meta RTO/RPO do ACE-PCN-01.",
        ),
        (
            "Adquirir equipamento dedicado para o portal",
            bruno,
            20,
            "cancel",
            "Aquisição substituída pelo uso da infraestrutura de nuvem contratada.",
        ),
    )
    for position, (title, assignee, offset, transition, note) in enumerate(scenarios, start=1):
        task = create_task(
            actor=admin,
            project=project,
            title=title,
            description=note,
            parent=recovery if position in {4, 5} else infrastructure,
            position=position,
            acceptance_criteria="Validação técnica registrada no checklist e evidências anexadas à tarefa.",
            assignee=assignee,
            start_date=context.today - timedelta(days=14),
            due_date=context.today + timedelta(days=offset),
            priority="HIGH" if offset < 0 else "NORMAL",
        )
        tasks.append(task)
        follow_task(actor=bruno, task=task)
        item = add_checklist_item(actor=assignee, task=task, title="Registrar a validação técnica")
        if transition == "done":
            toggle_checklist_item(actor=assignee, item=item)
            comment = add_comment(actor=assignee, task=task, body=note)
            add_attachment(
                actor=assignee,
                task=task,
                comment=comment,
                upload=_text_upload(
                    "inventario-dependencias.txt",
                    "Portal de Serviços → Protocolo → Barramento de Integração → Cluster de aplicação.\nValidar também as relações registradas na topologia do catálogo.\n",
                ),
            )
        if transition in {"done", "wait", "block"}:
            task = transition_task(actor=assignee, task=task, action="start")
        if transition:
            task = transition_task(actor=assignee, task=task, action=transition, justification=note)
        if transition != "done":
            add_comment(actor=assignee, task=task, body=note)
    create_task(
        actor=admin,
        project=project,
        parent=validation,
        position=2,
        acceptance_criteria="Roteiro revisado por arquiteto e vinculado à mudança CHG-ACE-001.",
        title="Revisar roteiro de rollback do cluster",
        description="Revisão por arquiteto antes da janela de mudança CHG-ACE-001.",
        required_role=AccessRole.objects.get(pk="SERVICE_ARCHITECT"),
        start_date=context.today,
        due_date=context.today + timedelta(days=5),
    )
    handover = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=project_delivery,
        title="Preparar transição assistida",
        position=4,
        acceptance_criteria="Equipe de sustentação preparada para receber o ambiente.",
    )
    handover_task = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=handover,
        title="Revisar orientações com a sustentação",
        position=1,
        start_date=context.today,
        due_date=context.today + timedelta(days=10),
        acceptance_criteria="Orientações revisadas e dúvidas registradas.",
    )
    add_checklist_item(actor=bruno, task=handover_task, title="Confirmar acesso ao roteiro operacional")
    portal_acceptance = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=validation,
        title="Aceite da redundância do portal",
        structure_type="MILESTONE",
        position=3,
        start_date=context.today + timedelta(days=35),
        due_date=context.today + timedelta(days=35),
        description="Decisão de entrada em operação após o exercício de recuperação.",
        acceptance_criteria="Áreas usuárias e TIC aprovam a ata com os resultados de RTO/RPO.",
    )
    save_dependency(actor=admin, predecessor=tasks[1], successor=tasks[4], lag=1)
    save_dependency(actor=admin, predecessor=tasks[2], successor=tasks[4])
    save_dependency(actor=admin, predecessor=tasks[4], successor=portal_acceptance)
    _seed_project_records(
        context,
        project,
        delivery=infrastructure,
        estimated="80000.00",
        actual="32000.00",
        scope="Implantar segundo nó, replicação, conectividade e homologar a recuperação do portal.",
        risk_title="Atraso na liberação de conectividade pelo fornecedor",
        risk_response="Escalonar a liberação com o fiscal do contrato e testar a rota antes da homologação.",
    )
    training = create_project(
        actor=admin,
        code="ACE-PRJ-02",
        products=[context.product],
        title="Capacitação em recuperação de serviços",
        description="Preparar a capacitação prevista em ACE-PESSOAL-01 para operação do ambiente redundante.",
        manager=bruno,
        unit=context.units["TIC"],
        planned_start=context.today + timedelta(days=15),
        planned_end=context.today + timedelta(days=60),
        institutional_objective=context.institutional_objective_version.objective,
    )

    PlanningActionProjectLink.objects.create(action=action, project=training, created_by=admin)
    training_delivery = update_task(
        actor=admin,
        task=training.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Equipe capacitada em recuperação de serviços",
        acceptance_criteria="Oficina realizada e autonomia dos operadores avaliada.",
    )
    preparation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=1,
        parent=training_delivery,
        title="Preparação da capacitação",
        description="Organizar instrutor, laboratório, material e participantes.",
        acceptance_criteria="Laboratório testado e material aprovado pela equipe de operação.",
    )
    execution = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=2,
        parent=training_delivery,
        title="Execução e avaliação da capacitação",
        description="Realizar oficina prática e avaliar a autonomia dos operadores.",
        acceptance_criteria="Participantes executam o roteiro de recuperação e registram a avaliação.",
    )
    organization = create_task(
        actor=admin,
        project=training,
        parent=preparation,
        position=1,
        acceptance_criteria="Instrutor confirmado, participantes convocados e laboratório reservado.",
        assignee=bruno,
        title="Organizar capacitação em recuperação de serviços",
        description="Definir instrutor, participantes e laboratório para a ação ACE-PESSOAL-01.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=7),
    )

    material = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=2,
        title="Preparar laboratório e roteiro de recuperação",
        description="Reproduzir o ambiente redundante em laboratório e revisar o roteiro de exercícios.",
        acceptance_criteria="Roteiro executado integralmente em laboratório sem acesso à produção.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=12),
    )
    ready = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=3,
        title="Prontidão da capacitação aprovada",
        structure_type="MILESTONE",
        start_date=training.planned_start + timedelta(days=15),
        due_date=training.planned_start + timedelta(days=15),
        description="Verificar infraestrutura, conteúdo e disponibilidade dos participantes.",
        acceptance_criteria="Gestor aprova material, laboratório e lista de participantes.",
    )
    workshop = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=1,
        title="Realizar oficina de recuperação de serviços",
        description="Simular falha do nó principal, failover e restauração em laboratório.",
        acceptance_criteria="Presença registrada e cada participante conclui o exercício prático.",
        start_date=training.planned_start + timedelta(days=18),
        due_date=training.planned_start + timedelta(days=22),
    )
    evaluation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=2,
        title="Consolidar avaliação dos operadores",
        description="Consolidar resultados dos exercícios e identificar reforços de capacitação.",
        acceptance_criteria="Pelo menos 80% dos participantes executam a recuperação sem auxílio.",
        start_date=training.planned_start + timedelta(days=25),
        due_date=training.planned_start + timedelta(days=30),
    )
    finished = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=3,
        title="Equipe habilitada para recuperação",
        structure_type="MILESTONE",
        description="Aceite da capacitação pelo gestor e pela equipe de operação.",
        acceptance_criteria="Relatório de avaliação aprovado e material disponibilizado à sustentação.",
        start_date=training.planned_end,
        due_date=training.planned_end,
    )
    save_dependency(actor=admin, predecessor=organization, successor=material, dependency_type="SS")
    for predecessor, successor in (
        (organization, ready),
        (material, ready),
        (ready, workshop),
        (workshop, evaluation),
        (evaluation, finished),
    ):
        save_dependency(actor=admin, predecessor=predecessor, successor=successor)
    _seed_project_records(
        context,
        training,
        delivery=preparation,
        estimated="12000.00",
        actual="0.00",
        scope="Preparar laboratório, capacitar operadores e avaliar a recuperação de serviços em oficina prática.",
        risk_title="Indisponibilidade dos operadores durante a oficina",
        risk_response="Reservar agenda com antecedência e dividir participantes em turmas com cobertura operacional.",
    )

    _seed_scrum_software(context)


def _seed_scrum_software(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    project = create_project(
        actor=admin,
        code="ACE-PRJ-03",
        title="Evolução do Portal de Serviços",
        description="Desenvolver o software do portal em incrementos: autenticação, solicitações, notificações e acompanhamento dos serviços digitais.",
        manager=bruno,
        manager_role="SCRUM_MASTER",
        products=[context.product],
        approach="SCRUM",
        scrum_enabled=True,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=context.today - timedelta(days=28),
        planned_end=context.today + timedelta(days=90),
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=PlanningAction.objects.get(code="ACE-ACAO-01"),
        project=project,
        created_by=admin,
    )
    add_project_member(actor=admin, project=project, user=diego, unit=context.units["TIC"])
    add_project_member(actor=admin, project=project, user=katia, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    sprints = []
    for title, goal, start, end in (
        (
            "Sprint 1 — Fundação do portal",
            "Disponibilizar autenticação e uma base de software testada.",
            -28,
            -15,
        ),
        (
            "Sprint 2 — Solicitações digitais",
            "Permitir registrar solicitações e acompanhar o atendimento.",
            -7,
            6,
        ),
        ("Sprint 3 — Gestão do atendimento", "Oferecer indicadores para a equipe gestora.", 7, 20),
        ("Sprint 4 — Integração com protocolo", "Integrar solicitações ao protocolo institucional.", 21, 34),
    ):
        sprints.append(
            save_scrum(
                actor=admin,
                project=project,
                kind="sprints",
                values={
                    "title": title,
                    "goal": goal,
                    "start_date": context.today + timedelta(days=start),
                    "end_date": context.today + timedelta(days=end),
                },
            )
        )
    # Each delivery has implementation and validation work, using the same lifecycle as the UI.
    stories = (
        (
            "Autenticação do cidadão",
            "Cidadão entra e sai com segurança; sessões expiradas exigem nova autenticação.",
            "Implementar autenticação e sessão",
            "Testar login, logout e expiração",
            0,
            ("done", "done"),
        ),
        (
            "Solicitação de serviços digitais",
            "Cidadão envia uma solicitação válida e recebe um número de acompanhamento.",
            "Implementar formulário e API de solicitações",
            "Homologar fluxo de solicitação",
            1,
            ("start", "wait"),
        ),
        (
            "Notificações de andamento",
            "Mudanças de situação notificam o cidadão sem duplicar mensagens.",
            "Integrar envio de notificações",
            "Testar retentativas e deduplicação",
            1,
            ("block", ""),
        ),
        (
            "Controle de acesso da equipe",
            "Atendentes acessam apenas solicitações autorizadas pelo seu perfil.",
            "Implementar permissões por perfil",
            "Validar isolamento entre perfis",
            1,
            ("done", "done"),
        ),
        (
            "Painel de atendimento",
            "Gestor consulta volume de solicitações e tempo de atendimento por serviço.",
            "Implementar indicadores de atendimento",
            "Validar filtros e totais do painel",
            2,
            ("", ""),
        ),
        (
            "Integração com protocolo",
            "Solicitação gera um protocolo institucional e permite consultar sua situação.",
            "Implementar cliente da API de protocolo",
            "Testar contrato da integração",
            3,
            ("", ""),
        ),
        (
            "Portal acessível em dispositivos móveis",
            "Fluxos principais funcionam por teclado e em telas de 390 pixels.",
            "Adaptar formulários para dispositivos móveis",
            "Criar aplicativo nativo separado",
            None,
            ("", "cancel"),
        ),
        (
            "Busca no catálogo de serviços",
            "Cidadão encontra serviços por nome e categoria, com orientação quando não há resultados.",
            "Implementar busca e filtros de serviços",
            "Validar relevância e estado sem resultados",
            None,
            ("", ""),
        ),
    )
    deliveries = []
    future_tasks = []
    for title, criteria, implementation, validation, sprint_index, actions in stories:
        if not deliveries:
            initial = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
            item = save_scrum(
                actor=admin, project=project, kind="backlog", values={"delivery_id": initial.pk}
            )
        else:
            item = None
        item = save_scrum(
            actor=admin,
            project=project,
            kind="backlog",
            pk=item.pk if item else None,
            values={
                "title": title,
                "description": f"Incremento de software do Portal de Serviços: {title.lower()}.",
                "acceptance_criteria": criteria,
            },
        )
        deliveries.append(item)
        start = (
            sprints[sprint_index].start_date
            if sprint_index is not None
            else context.today + timedelta(days=35)
        )
        end = (
            sprints[sprint_index].end_date if sprint_index is not None else context.today + timedelta(days=48)
        )
        for index, (task_title, action) in enumerate(zip((implementation, validation), actions, strict=True)):
            assignee = diego if index == 0 else katia
            task = create_task(
                actor=admin,
                project=project,
                parent=item.delivery,
                position=index,
                title=task_title,
                description=criteria,
                acceptance_criteria=criteria,
                assignee=assignee,
                start_date=start,
                due_date=end,
                priority="HIGH" if sprint_index == 1 else "NORMAL",
            )
            checklist = add_checklist_item(
                actor=assignee, task=task, title="Registrar validação dos critérios de aceite"
            )
            if action == "done":
                toggle_checklist_item(actor=assignee, item=checklist)
            if action in {"done", "wait"}:
                task = transition_task(actor=assignee, task=task, action="start")
            if action:
                note = {
                    "done": "Implementação revisada e critérios de aceite validados em homologação.",
                    "start": "Desenvolvimento em andamento com revisão de código pela equipe.",
                    "wait": "Aguardando validação do formulário pela área de atendimento.",
                    "block": "Aguardando credenciais do serviço de envio de mensagens em homologação.",
                    "cancel": "Aplicativo nativo substituído pelo portal responsivo, sem instalação adicional.",
                }[action]
                task = transition_task(actor=assignee, task=task, action=action, justification=note)
                add_comment(actor=assignee, task=task, body=note)
            if sprint_index in {2, 3}:
                future_tasks.append(task)
        if sprint_index is not None:
            scrum_action(
                actor=admin,
                project=project,
                operation="allocate",
                item=item.pk,
                sprint=sprints[sprint_index].pk,
            )
        if actions == ("done", "done"):
            scrum_action(actor=admin, project=project, operation="complete", item=item.pk)
    scrum_action(actor=admin, project=project, operation="start", sprint=sprints[0].pk)
    scrum_action(actor=admin, project=project, operation="close", sprint=sprints[0].pk)
    scrum_action(actor=admin, project=project, operation="start", sprint=sprints[1].pk)
    milestone = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="MILESTONE",
        parent=deliveries[-1].delivery,
        title="Aceite da versão integrada do portal",
        start_date=context.today + timedelta(days=40),
        due_date=context.today + timedelta(days=40),
        description="Revisão do incremento com a responsável pelo produto.",
        acceptance_criteria="Solicitações, permissões, painel e protocolo demonstrados e aceitos em homologação.",
    )
    save_dependency(actor=admin, predecessor=future_tasks[0], successor=future_tasks[1], dependency_type="SS")
    save_dependency(actor=admin, predecessor=future_tasks[2], successor=future_tasks[3], dependency_type="SS")
    save_dependency(actor=admin, predecessor=future_tasks[3], successor=milestone)
    _seed_project_records(
        context,
        project,
        delivery=deliveries[1].delivery,
        estimated="60000.00",
        actual="18000.00",
        scope="Desenvolver e homologar incrementos do portal, priorizados no backlog e entregues em sprints de duas semanas.",
        risk_title="Indisponibilidade da API de protocolo em homologação",
        risk_response="Validar o contrato da API na Sprint 3 e reservar apoio da equipe de integração antes da Sprint 4.",
    )


def _seed_project_records(context, project, *, delivery, estimated, actual, scope, risk_title, risk_response):
    admin = context.users[SEED_OPERATOR_USERNAME]
    save_resource(
        actor=admin,
        project=project,
        kind="abertura",
        values={
            "justification": project.description,
            "scope": scope,
            "sponsor": "Diretoria de Tecnologia da Informação e Comunicação",
            "success_criteria": delivery.acceptance_criteria,
        },
    )
    for name, role, expectations in (
        ("Coordenação de TIC", "Patrocinador", "Entregas aceitas dentro do prazo e orçamento aprovados."),
        (
            "Equipe de operação",
            "Responsável pela sustentação",
            "Roteiros testados e conhecimento transferido.",
        ),
        (
            "Áreas usuárias do portal",
            "Validador do serviço",
            "Continuidade do atendimento durante a transição.",
        ),
    ):
        save_resource(
            actor=admin,
            project=project,
            kind="partes-interessadas",
            values={
                "name": name,
                "role": role,
                "expectations": expectations,
            },
        )
    cost = save_resource(
        actor=admin,
        project=project,
        kind="custos",
        values={
            "delivery": delivery,
            "description": delivery.title,
            "estimated": Decimal(estimated),
            "actual": Decimal(actual),
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="riscos",
        values={
            "title": risk_title,
            "assessment": "Probabilidade média e impacto alto: pode postergar o aceite da entrega.",
            "response": risk_response,
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="mudancas",
        values={
            "title": "Reserva adicional de suporte especializado",
            "justification": "Solicitar reforço técnico para apoiar a validação das entregas.",
            "scope_impact": "Apoio especializado durante a validação, preservando as entregas previstas.",
            "schedule_impact": "Sem alteração das datas; decisão necessária antes da execução dos exercícios.",
            "cost_impact": "Acréscimo proposto de R$ 2.000,00, sujeito à aprovação do gestor.",
            "cost": cost,
            "proposed_estimated": Decimal(estimated) + Decimal("2000.00"),
        },
    )
    create_baseline(
        actor=admin,
        project=project,
        title="Cronograma de referência para aceite",
        justification="Registrar EAP, marcos e dependências para comparar a execução do projeto.",
    )


def _seed_monitoring(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    revision = context.planning_plan.current_revision
    action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=revision)
    commitment = PlanningIndicatorCommitment.objects.get(plan_revision=revision)
    budget = PlanningBudgetItem.objects.get(plan_revision=revision)
    risk = PlanningRisk.objects.get(plan_revision=revision)
    # Use the last closed month and reuse the contractual measurement: one source of truth.
    measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    period = revision.monitoring_periods.get(
        period_start=measurement.period_start,
        period_end=measurement.period_end,
    )
    _checked(
        PlanningObjectiveUpdate,
        period=period,
        objective_version=objective,
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
        narrative="Disponibilidade de 99,7%, inferior à meta de 99,9%; redundância ainda em implantação.",
        updated_by=bruno,
    )
    _checked(
        PlanningActionUpdate,
        period=period,
        action=action,
        status="AT_RISK",
        progress_percent=62,
        narrative="Implantação parcial; conectividade do segundo nó pendente e recuperação acima do RTO.",
        updated_by=bruno,
    )
    set_planning_indicator_measurement(
        period,
        bruno,
        commitment=commitment,
        existing_measurement=measurement,
        narrative="Medição aprovada da fiscalização do contrato de nuvem, incluindo glosa de R$ 500,00.",
    )
    _checked(
        PlanningBudgetExecution,
        period=period,
        budget_item=budget,
        committed_amount=Decimal("70000.00"),
        executed_amount=Decimal("40000.00"),
        narrative="Empenho e execução desta competência para implantação da redundância.",
        updated_by=bruno,
    )
    _checked(
        PlanningRiskUpdate,
        period=period,
        risk=risk,
        status="TREATING",
        probability=3,
        impact=4,
        narrative="Liberação de conectividade pendente; fornecedor acionado para não comprometer o cronograma.",
        updated_by=bruno,
    )
    review = _checked(
        PlanningManagementReview,
        period=period,
        action=action,
        has_deviation=True,
        analysis="Disponibilidade abaixo da meta e recuperação parcial no exercício de continuidade.",
        disposition="CORRECT",
        rationale="Corrigir o acionamento do fornecedor e repetir o exercício.",
        updated_by=bruno,
    )
    task = Task.objects.get(project__code="ACE-PRJ-01", title="Repetir exercício de recuperação do portal")
    _checked(
        PlanningImprovement,
        review=review,
        task=task,
        owner=task.assignee,
        due_date=task.due_date,
        description=task.description,
    )
    period = submit_monitoring_period(period, bruno, admin)
    decide_monitoring_period(
        period,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        reference="CGTIC-ACE-MON-01",
        decided_on=context.today,
        opinion="Resultados reconhecidos; executar a correção e verificar RTO/RPO.",
        evidence_url="https://sei.example.invalid/decisoes/ace-monitoramento-01",
    )


def _seed_operations(context: SyntheticContext) -> None:
    elena = context.users["elena.contratos"]
    content = (
        "number;year;supplier_name;tax_id;tax_country;object;unit;status;phase;"
        "manager;manager_registration;technical_reviewer;technical_reviewer_registration;start_date;end_date;value\n"
        f"ACE-IMP-001;{context.today.year};[ACE] Fornecedor importado;{_cnpj('423456780001')};BR;"
        "Serviço importado pela planilha de aceite;TIC;NORMAL;EXECUTION;"
        f"Elena Contratos;ACE-1005;João Multifuncão;ACE-1010;"
        f"{date(context.today.year, 1, 1).isoformat()};"
        f"{date(context.today.year + 1, 1, 1).isoformat()};125000.00\n"
    ).encode()
    batch = stage_csv(content, "contratos-ace.csv", elena)
    confirm_import(batch)
    export = ExportRequest.objects.create(
        requested_by=elena,
        format=ExportFormat.CSV,
        resource="CONTRACTS",
        parameters={"scenario": "acceptance"},
    )
    generate_export(export)


@transaction.atomic
def _seed_domain(release: SCFCatalogRelease) -> SyntheticContext:
    user_model = get_user_model()
    seed_operator = _ensure_seed_operator()
    usernames = (
        "admin.local",
        "bruno.governanca",
        "carla.conformidade",
        "diego.arquiteto",
        "elena.contratos",
        "gina.editorial",
        "joao.multifuncao",
        "katia.tic",
    )
    users = {item.username: item for item in user_model.objects.filter(username__in=usernames)}
    missing = sorted(set(usernames) - set(users))
    if missing:
        raise CommandError(f"Execute bootstrap_acceptance antes de carregar os dados: ausentes={missing}.")
    users[SEED_OPERATOR_USERNAME] = seed_operator
    units = {item.code: item for item in OrganizationUnit.objects.filter(code__in=["ORG", "TIC", "ADM"])}
    if set(units) != {"ORG", "TIC", "ADM"}:
        raise CommandError("As unidades ORG, TIC e ADM devem existir antes da carga sintética.")
    context = SyntheticContext(
        today=timezone.localdate(),
        now=timezone.now(),
        units=units,
        users=users,
        release=release,
        references=_seed_references(),
        services={},
        processes={},
        suppliers={},
        contracts={},
    )
    _seed_portfolio(context)
    _seed_contracts(context)
    _seed_governance(context)
    _seed_planning(context)
    _seed_compliance(context)
    _finish_governance_execution(context)
    _seed_work(context)
    _seed_monitoring(context)
    _verify_execution_data()
    _seed_publications(context)
    _seed_operations(context)
    return context


def _created_id(result, item_type: str) -> str:
    if isinstance(result, dict):
        value = result.get("id")
    elif isinstance(result, list) and result and isinstance(result[0], dict):
        value = result[0].get("id")
    else:
        value = None
    if not value:
        raise CommandError(f"O GLPI não retornou o ID do registro {item_type} criado: {result!r}")
    return str(value)


def _glpi_named(client, item_type: str, name: str, payload: dict) -> str:
    for item in client.list(item_type, start=0, limit=500):
        if str(item.get("name") or "") == name:
            return str(item["id"])
    return _created_id(client.create(item_type, {"name": name, **payload}), item_type)


def _bind_acceptance_mapping(
    connection: GLPIConnection,
    entity_type: str,
    external_type: str,
    external_id: str,
    local_id,
) -> ExternalMapping:
    owned_elsewhere = (
        ExternalMapping.objects.filter(entity_type=entity_type, local_id=local_id)
        .exclude(
            connection=connection,
            external_type=external_type,
            external_id=external_id,
        )
        .exists()
    )
    if owned_elsewhere:
        raise CommandError(f"O registro local {entity_type}:{local_id} já pertence a outro mapeamento GLPI.")
    mapping, _created = ExternalMapping.objects.get_or_create(
        connection=connection,
        external_type=external_type,
        external_id=external_id,
        defaults={"entity_type": entity_type, "local_id": local_id},
    )
    if mapping.entity_type != entity_type or (mapping.local_id is not None and mapping.local_id != local_id):
        raise CommandError(
            f"O identificador GLPI {external_type}:{external_id} já possui outro vínculo local."
        )
    if mapping.local_id is None:
        mapping.local_id = local_id
        mapping.save(update_fields=["local_id", "updated_at"])
    return mapping


def _seed_glpi(context: SyntheticContext) -> None:
    connection = GLPIConnection.objects.get(name=GLPI_CONNECTION_NAME, enabled=True)
    client = client_for(connection)
    ids: dict[str, str] = {}
    try:
        for key, supplier in context.suppliers.items():
            external_id = _glpi_named(
                client,
                "Supplier",
                supplier.legal_name,
                {
                    "comment": supplier.trade_name,
                    "registration_number": supplier.tax_id,
                    "is_deleted": False,
                },
            )
            ids[f"supplier:{key}"] = external_id
            _bind_acceptance_mapping(
                connection,
                ExternalEntityType.SUPPLIER,
                "Supplier",
                external_id,
                supplier.pk,
            )
        for key, label, item_type in (
            ("computer", "[ACE] Servidor de aplicação 01", "Computer"),
            ("network", "[ACE] Balanceador de rede", "NetworkEquipment"),
            ("appliance", "[ACE] Cofre de credenciais", "Appliance"),
            ("software", "[ACE] Plataforma de Protocolo", "Software"),
        ):
            ids[f"ci:{key}"] = _glpi_named(client, item_type, label, {})
        for key, contract in context.contracts.items():
            instrument = contract.instruments.filter(instrument_type=InstrumentType.ORIGINAL).first()
            external_name = f"[ACE] {contract.display_number} — {contract.object}"[:255]
            existing = next(
                (
                    item
                    for item in client.list("Contract", start=0, limit=500)
                    if str(item.get("num") or "") == contract.display_number
                ),
                None,
            )
            if existing:
                external_id = str(existing["id"])
            else:
                external_id = _created_id(
                    client.create(
                        "Contract",
                        {
                            "name": external_name,
                            "num": contract.display_number,
                            "begin_date": instrument.start_date.isoformat()
                            if instrument and instrument.start_date
                            else None,
                            "duration": (
                                (instrument.end_date.year - instrument.start_date.year) * 12
                                + instrument.end_date.month
                                - instrument.start_date.month
                                if instrument and instrument.start_date and instrument.end_date
                                else None
                            ),
                            "cost": str(contract.current_value or "0"),
                            "suppliers_id": ids[
                                "supplier:conflict"
                                if key == "conflict"
                                else ("supplier:support" if key == "renewing" else "supplier:cloud")
                            ],
                            "is_deleted": contract.status == ContractStatus.CLOSED,
                        },
                    ),
                    "Contract",
                )
            ids[f"contract:{key}"] = external_id
            _bind_acceptance_mapping(
                connection,
                ExternalEntityType.CONTRACT,
                "Contract",
                external_id,
                contract.pk,
            )
        links = client.list("Contract_Item", start=0, limit=500)
        if not any(
            str(item.get("contracts_id")) == ids["contract:normal"]
            and str(item.get("items_id")) == ids["ci:computer"]
            and str(item.get("itemtype")) == "Computer"
            for item in links
        ):
            client.create(
                "Contract_Item",
                {
                    "contracts_id": ids["contract:normal"],
                    "items_id": ids["ci:computer"],
                    "itemtype": "Computer",
                },
            )
        ids["ticket"] = _glpi_named(
            client,
            "Ticket",
            "[ACE] Lentidão intermitente no portal",
            {"content": "Chamado sintético relacionado ao serviço público de demonstração.", "status": 2},
        )
        ids["change"] = _glpi_named(
            client,
            "Change",
            "[ACE] Atualização do cluster de aplicação",
            {"content": "Mudança sintética com janela e rollback documentados.", "status": 2},
        )
    finally:
        close_client(client)
    sync_connection({"connection_id": str(connection.pk)})
    for item_type, external_id in (("Ticket", ids["ticket"]), ("Change", ids["change"])):
        event = WebhookEvent.objects.create(
            connection=connection,
            delivery_id=f"acceptance-{item_type.lower()}-{external_id}",
            payload={"itemtype": item_type, "id": external_id},
        )
        process_webhook({"event_id": event.pk})
    failed = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="acceptance-intentional-invalid-payload",
        payload={"scenario": "diagnostic-state"},
    )
    try:
        process_webhook({"event_id": failed.pk})
    except ValueError:
        pass
    failed.refresh_from_db()
    if failed.state != WebhookState.FAILED:
        raise CommandError("O webhook diagnóstico não foi registrado como falho.")


def _verify_execution_data() -> None:
    software = Project.objects.filter(code="ACE-PRJ-03", approach="SCRUM", scrum_enabled=True).first()
    if software is None or software.manager_role != "SCRUM_MASTER" or not software.product_managers.exists():
        raise CommandError("Projeto de software Scrum ausente ou incompleto no dataset.")
    if not (
        software.backlog_items.count() >= 8
        and software.sprints.filter(state="CLOSED", items__result__outcome="DONE").exists()
        and software.sprints.filter(state="ACTIVE", items__allocated=True).exists()
        and software.sprints.filter(state="PLANNED").count() >= 2
        and software.backlog_items.filter(state="PENDING").exclude(sprint_entries__allocated=True).exists()
    ):
        raise CommandError("Backlog e sprints do projeto de software Scrum estão incompletos.")
    for item in software.backlog_items.all():
        item.full_clean()
        if item.state == "DONE" and item.tasks.exclude(status__in=["DONE", "CANCELLED"]).exists():
            raise CommandError("Entrega Scrum aceita contém tarefas abertas.")
    for sprint in software.sprints.all():
        sprint.full_clean()
        for entry in sprint.items.all():
            entry.full_clean()
    projects = Project.objects.filter(code__startswith="ACE-PRJ-")
    for project in projects:
        project.full_clean()
        if not (
            project.tasks.filter(structure_type="PACKAGE", children__isnull=False).exists()
            and project.tasks.filter(structure_type="MILESTONE").exists()
            and project.schedule_baselines.exists()
            and hasattr(project, "charter")
            and project.stakeholders.exists()
            and project.costs.exists()
            and project.project_risks.exists()
            and project.change_requests.exists()
            and TaskDependency.objects.filter(predecessor__project=project).exists()
        ):
            raise CommandError(f"Planejamento detalhado incompleto no projeto {project.code}.")
        for dependency in TaskDependency.objects.filter(predecessor__project=project):
            dependency.full_clean()
        for task in project.tasks.all():
            task.full_clean()
            if task.is_terminal != (task.closed_at is not None):
                raise CommandError(f"Encerramento inconsistente na tarefa {task.title}.")
            if task.status == "DONE" and task.checklist.filter(completed_at__isnull=True).exists():
                raise CommandError(f"Checklist incompleto na tarefa concluída {task.title}.")
    for improvement in PlanningImprovement.objects.filter(
        review__period__plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
    ).select_related("task"):
        if improvement.task and (
            improvement.owner_id != improvement.task.assignee_id
            or improvement.due_date != improvement.task.due_date
        ):
            raise CommandError("A providência PDCA diverge do responsável ou prazo da tarefa vinculada.")
    for execution in PlanningBudgetExecution.objects.filter(
        period__plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
    ).select_related("budget_item"):
        execution.full_clean()
        if execution.budget_item.fiscal_year != execution.period.period_start.year:
            raise CommandError("A execução orçamentária pertence a outro exercício fiscal.")
        if (
            not Decimal("0")
            <= execution.executed_amount
            <= execution.committed_amount
            <= execution.budget_item.planned_amount
        ):
            raise CommandError("A execução orçamentária de demonstração excede o valor planejado.")
    if not PlanningMonitoringPeriod.objects.filter(
        plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
        state="APPROVED",
        indicator_measurements__measurement__source_reference="MON-ACE-001",
        indicator_measurements__measurement__state=MeasurementState.APPROVED,
    ).exists():
        raise CommandError("O acompanhamento deve reutilizar a medição aprovada da fiscalização.")


def _dataset_counts() -> dict[str, int]:
    return {
        "projects": Project.objects.filter(code__startswith="ACE-PRJ-").count(),
        "manual_tasks": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", origin=TaskOrigin.MANUAL
        ).count(),
        "project_packages": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", structure_type="PACKAGE"
        ).count(),
        "project_milestones": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", structure_type="MILESTONE"
        ).count(),
        "project_dependencies": TaskDependency.objects.filter(
            predecessor__project__code__startswith="ACE-PRJ-"
        ).count(),
        "scrum_backlog_items": BacklogItem.objects.filter(project__code="ACE-PRJ-03").count(),
        "scrum_sprints": Sprint.objects.filter(project__code="ACE-PRJ-03").count(),
        "monitoring_reports": PlanningMonitoringPeriod.objects.filter(state="APPROVED").count(),
        "planning_improvements": PlanningImprovement.objects.count(),
        "services": Service.objects.count(),
        "products": Product.objects.count(),
        "applications": Application.objects.count(),
        "configuration_items": ConfigurationItem.objects.count(),
        "processes": ITProcess.objects.count(),
        "suppliers": Supplier.objects.count(),
        "contracts": Contract.objects.count(),
        "guiding_documents": GuidingDocument.objects.count(),
        "institutional_objectives": InstitutionalObjectiveVersion.objects.count(),
        "institutional_themes": InstitutionalTheme.objects.count(),
        "institutional_indicator_targets": InstitutionalIndicatorTarget.objects.count(),
        "planning_guiding_documents": PlanningGuidingDocument.objects.count(),
        "need_alignments": PlanningNeedAlignment.objects.count(),
        "planning_cycles": PlanningCycle.objects.count(),
        "planning_objectives": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE
        ).count(),
        "publications": Publication.objects.count(),
        "snapshots": PublishedSnapshot.objects.count(),
        "programs": ComplianceProgram.objects.count(),
        "assessments": ProgramControl.objects.filter(assessments__isnull=False).distinct().count(),
        "findings": ComplianceFinding.objects.count(),
        "evidence": EvidenceArtifact.objects.count(),
        "glpi_mappings": ExternalMapping.objects.count(),
    }


def verify_synthetic_data() -> dict[str, int]:
    release = SCFCatalogRelease.objects.filter(
        version=EXPECTED_SCF_VERSION,
        source_hash=EXPECTED_SCF_SHA256,
    ).first()
    if release is None:
        raise CommandError("O catálogo SCF 2026.2 validado não está disponível.")
    if (
        release.controls.count() != EXPECTED_SCF_SUMMARY["controls"]
        or release.domains.count() != EXPECTED_SCF_SUMMARY["domains"]
    ):
        raise CommandError("Os totais persistidos do catálogo SCF estão inconsistentes.")
    counts = _dataset_counts()
    minimums = {
        "projects": 3,
        "manual_tasks": 44,
        "project_packages": 13,
        "project_milestones": 4,
        "project_dependencies": 12,
        "scrum_backlog_items": 8,
        "scrum_sprints": 4,
        "monitoring_reports": 1,
        "planning_improvements": 1,
        "services": 2,
        "products": 1,
        "applications": 1,
        "configuration_items": 1,
        "processes": 2,
        "suppliers": 4,
        "contracts": 5,
        "guiding_documents": 3,
        "institutional_objectives": 1,
        "institutional_themes": 2,
        "institutional_indicator_targets": 3,
        "planning_guiding_documents": 1,
        "need_alignments": 1,
        "planning_cycles": 1,
        "planning_objectives": 1,
        "publications": 10,
        "snapshots": 7,
        "programs": 2,
        "assessments": 3,
        "findings": 3,
        "evidence": 2,
        "glpi_mappings": 10,
    }
    failures = {key: (minimum, counts[key]) for key, minimum in minimums.items() if counts[key] < minimum}
    if counts["planning_cycles"] != 1:
        failures["planning_cycles"] = (1, counts["planning_cycles"])
    if failures:
        raise CommandError(f"A carga sintética ficou incompleta: {failures}.")
    state_checks = {
        "measurement_returned": IndicatorMeasurement.objects.filter(state=MeasurementState.RETURNED).exists(),
        "guiding_document_returned": GuidingDocumentRevision.objects.filter(
            state=GuidingDocumentRevisionState.RETURNED
        ).exists(),
        "institutional_plan_approved": GuidingDocumentRevision.objects.filter(
            document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
            state=GuidingDocumentRevisionState.APPROVED,
        ).exists(),
        "institutional_plan_selected": PlanningGuidingDocument.objects.filter(
            document_revision__document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
            document_revision__state=GuidingDocumentRevisionState.APPROVED,
        ).exists(),
        "assessment_returned": ControlAssessment.objects.filter(state=AssessmentState.RETURNED).exists(),
        "publication_draft": Publication.objects.filter(state=PublicationState.DRAFT).exists(),
        "publication_review": Publication.objects.filter(state=PublicationState.REVIEW).exists(),
        "publication_returned": Publication.objects.filter(state=PublicationState.RETURNED).exists(),
        "publication_published": Publication.objects.filter(state=PublicationState.PUBLISHED).count() >= 7,
        "planning_consolidated": PlanningCycle.objects.filter(
            code=CURRENT_PLANNING_CODE,
            active=True,
            mode=PlanningMode.CONSOLIDATED,
            plans__kind=ICTPlanKind.CONSOLIDATED,
        ).exists(),
        "planning_contributor_authorized": RoleAssignment.objects.filter(
            user__username="katia.tic",
            unit__code="TIC",
            role__active=True,
            role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.PLANNING_CONTRIBUTE, "create"
            ),
        ).exists(),
        "rasci_complete": set(ControlResponsibility.objects.values_list("responsibility", flat=True))
        >= set(ResponsibilityKind.values),
        "glpi_conflict": ExternalMapping.objects.filter(state=SyncState.CONFLICT).exists(),
        "ticket_mapping": ExternalMapping.objects.filter(entity_type=ExternalEntityType.TICKET).exists(),
        "change_mapping": ExternalMapping.objects.filter(entity_type=ExternalEntityType.CHANGE).exists(),
        "failed_webhook": WebhookEvent.objects.filter(state=WebhookState.FAILED).exists(),
    }
    missing_states = sorted(key for key, present in state_checks.items() if not present)
    if missing_states:
        raise CommandError(f"Estados de diagnóstico ausentes na carga sintética: {missing_states}.")
    _verify_execution_data()
    return counts


@transaction.atomic
def load_synthetic_data(scf_path: str | Path) -> dict[str, object]:
    require_acceptance_mode()
    marker = _dataset_marker()
    if marker:
        marker_version = marker.metadata.get("dataset_version")
        if marker_version != DATASET_VERSION:
            raise CommandError(
                f"A base contém o dataset {marker_version!r}, mas o código exige {DATASET_VERSION!r}. "
                "Recrie o ambiente com podman compose -f compose.acceptance.yml down -v."
            )
        try:
            counts = verify_synthetic_data()
        except CommandError as exc:
            raise CommandError(
                f"O marcador do dataset existe, mas a carga não está íntegra: {exc} "
                "Recrie o ambiente com podman compose -f compose.acceptance.yml down -v."
            ) from exc
        return {"created": False, "counts": counts}
    if _domain_content_exists():
        raise CommandError(
            "A base contém dados de domínio sem o marcador de conclusão da carga sintética. "
            "Isso indica uma carga parcial ou uma base reutilizada. Recrie os volumes com "
            "podman compose -f compose.acceptance.yml down -v."
        )
    path = Path(scf_path)
    content = _validate_scf(path)
    actor = _ensure_seed_operator()
    if actor is None:
        raise CommandError("Execute bootstrap_acceptance antes de load_synthetic_data.")
    release = _import_catalog(content, path.name, actor)
    context = _seed_domain(release)
    _seed_glpi(context)
    counts = verify_synthetic_data()
    AuditEvent.append(
        action=DATASET_ACTION,
        object_type="acceptance.dataset",
        object_id=DATASET_OBJECT_ID,
        actor=actor,
        source="SYSTEM",
        metadata={
            "dataset_version": DATASET_VERSION,
            "scf_version": release.version,
            "scf_sha256": release.source_hash,
            "counts": counts,
        },
    )
    return {"created": True, "counts": counts}
