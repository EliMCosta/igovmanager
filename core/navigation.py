from __future__ import annotations

from dataclasses import dataclass

from django.urls import reverse

from core.models import CapabilityCode


@dataclass(frozen=True)
class NavigationItem:
    key: str
    label: str
    url_name: str
    section: str | None = None
    area: str | None = None
    branch: str | None = None
    icon: str = ""
    global_capabilities: tuple[str, ...] = ()


@dataclass(frozen=True)
class BreadcrumbSpec:
    label: str
    url_name: str = ""
    label_source: str = ""
    label_prefix: str = ""
    url_arg_sources: tuple[str, ...] = ()
    url_query: str = ""


@dataclass(frozen=True)
class RouteOwner:
    item: str
    current_label: str | None = None
    label_source: str | None = None
    label_prefix: str = ""
    parents: tuple[tuple[str, str], ...] = ()
    local_item: str = ""
    context_parents: tuple[BreadcrumbSpec, ...] = ()


SECTIONS = {
    "governance": "Governança",
    "management": "Gestão",
    "portfolio": "Portfólio",
    "operation": "Operação",
    "settings": "Configurações",
}

AREAS = {
    "compliance": ("Conformidade", "compliance:program-list"),
}

BRANCHES = {
    "compliance-assessment": "Avaliação de controles",
    "compliance-external-audit": "Auditoria",
    "compliance-results": "Resultados",
}

ITEMS = {
    "releases": NavigationItem("releases", "Versões e releases", "management:release-list", "management", icon="change"),
    "dashboard": NavigationItem("dashboard", "Visão geral", "management:dashboard", icon="dashboard"),
    "guiding_documents": NavigationItem(
        "guiding_documents",
        "Documentos direcionadores",
        "management:guiding-document-list",
        "governance",
        icon="normative",
    ),
    "planning": NavigationItem(
        "planning", "Planejamento de TIC", "management:planning-list", "governance", icon="target"
    ),
    "decisions": NavigationItem(
        "decisions", "Decisões e supervisão", "management:decision-list", "governance", icon="decision"
    ),
    "organization": NavigationItem(
        "organization", "Organização", "management:organization", "governance", icon="organization"
    ),
    "tasks": NavigationItem("tasks", "Tarefas", "management:task-list", "management", icon="briefcase"),
    "compliance": NavigationItem(
        "compliance",
        "Conformidade",
        "compliance:program-list",
        "management",
        "compliance",
        icon="check-circle",
    ),
    "risks": NavigationItem("risks", "Riscos", "management:risk-list", "management", icon="risk"),
    "indicators": NavigationItem(
        "indicators", "Indicadores e IMR", "management:indicator-list", "management", icon="indicator"
    ),
    "changes": NavigationItem("changes", "Mudanças", "management:change-list", "management", icon="change"),
    "continuity": NavigationItem(
        "continuity", "Continuidade", "management:continuity-list", "management", icon="continuity"
    ),
    "supplier-performance": NavigationItem(
        "supplier-performance",
        "Desempenho de fornecedores",
        "management:supplier-evaluation-list",
        "management",
        icon="supplier-score",
    ),
    "topology": NavigationItem(
        "topology", "Topologia e impacto", "management:topology", "management", icon="topology"
    ),
    "projects": NavigationItem(
        "projects", "Projetos", "management:project-list", "portfolio", icon="briefcase"
    ),
    "services": NavigationItem(
        "services", "Serviços", "management:service-list", "portfolio", icon="services"
    ),
    "products": NavigationItem(
        "products", "Produtos", "management:product-list", "portfolio", icon="services"
    ),
    "applications": NavigationItem(
        "applications", "Aplicações", "management:application-list", "portfolio", icon="services"
    ),
    "configuration-items": NavigationItem(
        "configuration-items",
        "Itens de configuração",
        "management:configuration-item-list",
        "portfolio",
        icon="services",
    ),
    "processes": NavigationItem(
        "processes", "Processos", "management:process-list", "portfolio", icon="processes"
    ),
    "suppliers": NavigationItem(
        "suppliers", "Fornecedores", "management:supplier-list", "portfolio", icon="suppliers"
    ),
    "contracts": NavigationItem(
        "contracts", "Contratos", "management:contract-list", "portfolio", icon="contracts"
    ),
    "publications": NavigationItem(
        "publications", "Publicações", "management:publication-list", "operation", icon="publication"
    ),
    "pages": NavigationItem(
        "pages",
        "Páginas institucionais",
        "management:page-list",
        "operation",
        icon="pages",
        global_capabilities=(CapabilityCode.PAGES_MANAGE,),
    ),
    "imports": NavigationItem(
        "imports",
        "Importações",
        "management:import-list",
        "operation",
        icon="import",
        global_capabilities=(
            CapabilityCode.CONTRACT_IMPORT_VIEW,
            CapabilityCode.CONTRACT_IMPORT_MANAGE,
            CapabilityCode.SCF_CATALOG_IMPORT,
        ),
    ),
    "exports": NavigationItem(
        "exports", "Exportações e relatórios", "management:export-list", "operation", icon="contracts"
    ),
    "jobs": NavigationItem(
        "jobs",
        "Fila de processamento",
        "management:job-list",
        "operation",
        icon="queue",
        global_capabilities=(CapabilityCode.JOBS_VIEW,),
    ),
    "audit": NavigationItem(
        "audit",
        "Trilha de auditoria",
        "management:audit-list",
        "operation",
        icon="audit",
        global_capabilities=(CapabilityCode.AUDIT_VIEW,),
    ),
    "notifications": NavigationItem("notifications", "Notificações", "management:notification-list"),
    "help": NavigationItem("help", "Ajuda", "management:help"),
    "compliance-programs": NavigationItem(
        "compliance-programs",
        "Programas e linhas de base",
        "compliance:program-list",
        "management",
        "compliance",
    ),
    "compliance-campaigns": NavigationItem(
        "compliance-campaigns",
        "Campanhas",
        "compliance:campaign-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-assessments": NavigationItem(
        "compliance-assessments",
        "Avaliações",
        "compliance:assessment-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-evidence": NavigationItem(
        "compliance-evidence",
        "Evidências",
        "compliance:evidence-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-external-audits": NavigationItem(
        "compliance-external-audits",
        "Auditorias e diligências",
        "compliance:external-audit-engagement-list",
        "management",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-external-reports": NavigationItem(
        "compliance-external-reports",
        "Relatórios recebidos",
        "compliance:external-report-list",
        "management",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-findings": NavigationItem(
        "compliance-findings",
        "Achados e providências",
        "compliance:finding-list",
        "management",
        "compliance",
        "compliance-results",
    ),
    "settings-overview": NavigationItem(
        "settings-overview", "Visão geral", "management:settings-overview", "settings"
    ),
    "settings-modules": NavigationItem(
        "settings-modules", "Módulos e menus", "management:module-settings", "settings"
    ),
    "settings-users": NavigationItem("settings-users", "Usuários", "management:user-list", "settings"),
    "settings-roles": NavigationItem(
        "settings-roles", "Papéis e permissões", "management:access-role-list", "settings"
    ),
    "settings-units": NavigationItem(
        "settings-units", "Unidades organizacionais", "management:unit-list", "settings"
    ),
    "integrations": NavigationItem("integrations", "Integrações", "management:integration-list", "settings"),
    "reference-values": NavigationItem(
        "reference-values", "Listas auxiliares", "management:reference-value-list", "settings"
    ),
}

ROUTES: dict[tuple[str, str], RouteOwner] = {}

# Destinos de listagem que precisam de uma entrada global, local ou contextual.
# O teste de arquitetura de informação compara este registro às rotas HTML.
NAVIGABLE_LIST_DESTINATIONS = frozenset(
    {
        "compliance:assessment-list",
        "compliance:campaign-list",
        "compliance:catalog-list",
        "compliance:evidence-list",
        "compliance:effective-control-list",
        "compliance:external-audit-engagement-list",
        "compliance:external-report-list",
        "compliance:finding-list",
        "compliance:program-list",
        "compliance:report-list",
        "compliance:tracking-list",
        "management:release-list",
        "management:access-role-list",
        "management:segregation-rule-list",
        "management:audit-list",
        "management:change-list",
        "management:continuity-list",
        "management:contract-list",
        "management:contract-review-list",
        "management:decision-list",
        "management:export-list",
        "management:import-list",
        "management:indicator-list",
        "management:integration-list",
        "management:job-list",
        "management:guiding-document-list",
        "management:notification-list",
        "management:objective-list",
        "management:page-list",
        "management:planning-list",
        "management:pool-policy-list",
        "management:process-list",
        "management:project-list",
        "management:publication-list",
        "management:publication-source-list",
        "management:reference-value-list",
        "management:risk-list",
        "management:grc-report-list",
        "management:risk-policy-list",
        "management:service-list",
        "management:product-list",
        "management:application-list",
        "management:configuration-item-list",
        "management:supplier-evaluation-list",
        "management:supplier-list",
        "management:task-list",
        "management:topology-inventory-list",
        "management:unit-list",
        "management:user-list",
    }
)


def _route(
    namespace: str,
    route_name: str,
    item: str,
    current_label: str | None = None,
    *,
    label_source: str | None = None,
    label_prefix: str = "",
    parents: tuple[tuple[str, str], ...] = (),
    local_item: str = "",
    context_parents: tuple[BreadcrumbSpec, ...] = (),
) -> None:
    ROUTES[(namespace, route_name)] = RouteOwner(
        item=item,
        current_label=current_label,
        label_source=label_source,
        label_prefix=label_prefix,
        parents=parents,
        local_item=local_item,
        context_parents=context_parents,
    )


def _routes(
    namespace: str,
    item: str,
    route_names: tuple[str, ...],
    *,
    local_item: str = "",
) -> None:
    for route_name in route_names:
        _route(namespace, route_name, item, local_item=local_item)


_route("management", "dashboard", "dashboard")
_route("management", "unit-scope-select", "dashboard")
_route("management", "task-list", "tasks")
_route("management", "task-create", "tasks", "Nova tarefa")
_route("management", "task-detail", "tasks", "Tarefa", label_source="task.title")
_route("management", "task-edit", "tasks", "Editar tarefa")
_routes(
    "management",
    "tasks",
    (
        "task-transition",
        "task-board-move",
        "task-claim",
        "task-assign",
        "task-return",
        "task-follow",
        "task-comment",
        "task-checklist-add",
        "task-checklist-toggle",
        "task-attachment-add",
        "task-attachment-download",
        "task-attachment-remove",
    ),
)
_route("management", "pool-policy-list", "tasks", "Políticas de filas de tarefas")
_route("management", "pool-policy-create", "tasks", "Nova política de fila de tarefas")
_route("management", "pool-policy-edit", "tasks", "Editar política de fila de tarefas")
_route("management", "project-list", "projects")
_route("management", "project-create", "projects", "Novo projeto")
_route("management", "project-detail", "projects", "Projeto", label_source="project.code")
_route("management", "project-edit", "projects", "Editar projeto")
_routes(
    "management",
    "projects",
    (
        "project-workspace",
        "project-scrum-create",
        "project-scrum-edit",
        "project-scrum-detail",
        "project-scrum-action",
        "project-records",
        "project-resource-create",
        "project-resource-edit",
        "project-record-action",
        "project-schedule",
        "project-dependency-create",
        "project-dependency-edit",
        "project-baseline-create",
        "project-card-move",
    ),
)
_route("management", "project-task-create", "projects", "Nova tarefa")
_routes(
    "management",
    "projects",
    ("project-transition", "project-member-add", "project-member-remove"),
)
_routes("management", "notifications", ("notification-list", "notification-read"))
_route("management", "notification-list", "notifications")
_route("management", "notification-read", "notifications", "Notificação")
_route("management", "help", "help")

_route("management", "planning-list", "planning", local_item="planning-cycles")
_routes(
    "management",
    "planning",
    (
        "planning-need-disposition",
        "planning-decision-evidence",
        "planning-action-projects",
        "planning-portfolio",
        "planning-action-project-create",
        "planning-cycle-create",
        "planning-cycle-detail",
        "planning-cycle-edit",
        "planning-team-member-create",
        "planning-team-member-edit",
        "planning-foundation-create",
        "planning-foundation-edit",
        "planning-campaign-edit",
        "planning-content-create",
        "planning-content-edit",
        "planning-content-delete",
        "planning-indicator-commitment-sync",
        "planning-need-create",
        "planning-need-edit",
        "planning-need-alignment-create",
        "planning-need-alignment-edit",
        "planning-need-alignment-delete",
        "planning-ict-alignment-create",
        "planning-ict-alignment-edit",
        "planning-ict-alignment-delete",
        "planning-need-action",
        "planning-foundation-action",
        "planning-foundation-decide",
        "planning-plan-revision-create",
        "planning-plan-revision-edit",
        "planning-plan-submit",
        "planning-plan-decide",
        "planning-plan-history-register",
        "planning-clone-annual",
        "planning-artifact-upload",
        "planning-artifact-withdraw",
        "planning-artifact-download",
        "planning-monitoring-detail",
        "planning-monitoring-update-create",
        "planning-monitoring-update-edit",
        "planning-monitoring-submit",
        "planning-monitoring-decide",
    ),
    local_item="planning-cycles",
)
_planning_cycle_parent = BreadcrumbSpec(
    "Ciclo",
    "management:planning-cycle-detail",
    label_source="navigation_cycle.code",
    url_arg_sources=("navigation_cycle.pk",),
)
_planning_strategy_plan_parent = BreadcrumbSpec(
    "Plano",
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=plan&section=strategy",
)
_planning_approval_plan_parent = BreadcrumbSpec(
    "Plano",
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=plan&section=approvals",
)
_planning_versions_plan_parent = BreadcrumbSpec(
    "Plano",
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=versions",
)
_planning_monitoring_parent = BreadcrumbSpec(
    "Período",
    "management:planning-monitoring-detail",
    label_source="navigation_period_label",
    label_prefix="Período ",
    url_arg_sources=("navigation_period.pk",),
)
_planning_monitoring_plan_parent = BreadcrumbSpec(
    "Plano",
    "management:planning-cycle-detail",
    label_source="navigation_period.plan_revision.plan.code",
    url_arg_sources=("navigation_period.plan_revision.plan.cycle_id",),
    url_query="?tab=execution",
)
_route(
    "management",
    "planning-cycle-create",
    "planning",
    "Novo ciclo",
    local_item="planning-cycles",
)
_route(
    "management",
    "planning-cycle-detail",
    "planning",
    "Ciclo",
    label_source="cycle.code",
    local_item="planning-cycles",
)
_route(
    "management",
    "planning-cycle-edit",
    "planning",
    "Editar ciclo",
    local_item="planning-cycles",
    context_parents=(_planning_cycle_parent,),
)
for _route_name, _label in (
    ("planning-team-member-create", "Novo integrante"),
    ("planning-team-member-edit", "Editar integrante"),
    ("planning-foundation-create", "Nova base comum"),
    ("planning-foundation-edit", "Editar base comum"),
    ("planning-campaign-edit", "Campanha de necessidades"),
    ("planning-content-create", "Novo conteúdo"),
    ("planning-content-edit", "Editar conteúdo"),
    ("planning-need-create", "Nova necessidade"),
    ("planning-need-edit", "Editar necessidade"),
    ("planning-need-alignment-create", "Vincular necessidade a OEI"),
    ("planning-need-alignment-edit", "Editar vínculo da necessidade ao OEI"),
    ("planning-ict-alignment-create", "Vincular OETIC a OEI"),
    ("planning-ict-alignment-edit", "Editar alinhamento OEI → OETIC"),
    ("planning-foundation-decide", "Deliberação da base"),
):
    _route(
        "management",
        _route_name,
        "planning",
        _label,
        local_item="planning-cycles",
        context_parents=(_planning_cycle_parent,),
    )
for _route_name, _label, _plan_parent in (
    (
        "planning-plan-revision-create",
        "Nova revisão do plano",
        _planning_strategy_plan_parent,
    ),
    (
        "planning-plan-revision-edit",
        "Editar revisão do plano",
        _planning_strategy_plan_parent,
    ),
    ("planning-plan-decide", "Deliberação do plano", _planning_approval_plan_parent),
    (
        "planning-plan-history-register",
        "Registrar plano histórico",
        _planning_versions_plan_parent,
    ),
    (
        "planning-artifact-upload",
        "Anexar plano assinado",
        _planning_versions_plan_parent,
    ),
):
    _route(
        "management",
        _route_name,
        "planning",
        _label,
        local_item="planning-cycles",
        context_parents=(_planning_cycle_parent, _plan_parent),
    )
_route(
    "management",
    "planning-monitoring-detail",
    "planning",
    "Período de monitoramento",
    label_source="navigation_period_label",
    local_item="planning-cycles",
    context_parents=(
        BreadcrumbSpec(
            "Ciclo",
            "management:planning-cycle-detail",
            label_source="period.plan_revision.plan.cycle.code",
            url_arg_sources=("period.plan_revision.plan.cycle_id",),
        ),
        BreadcrumbSpec(
            "Plano",
            "management:planning-cycle-detail",
            label_source="period.plan_revision.plan.code",
            url_arg_sources=("period.plan_revision.plan.cycle_id",),
            url_query="?tab=execution",
        ),
    ),
)
for _route_name, _label in (
    ("planning-monitoring-update-create", "Nova atualização"),
    ("planning-monitoring-update-edit", "Editar atualização"),
    ("planning-monitoring-decide", "Deliberação do acompanhamento"),
):
    _route(
        "management",
        _route_name,
        "planning",
        _label,
        local_item="planning-cycles",
        context_parents=(
            _planning_cycle_parent,
            _planning_monitoring_plan_parent,
            _planning_monitoring_parent,
        ),
    )
_route(
    "management",
    "objective-list",
    "planning",
    "Objetivos Estratégicos de TIC",
    local_item="planning-objectives",
)
_route(
    "management",
    "objective-detail",
    "planning",
    "Objetivo Estratégico de TIC",
    label_source="objective.title",
    parents=(("Objetivos Estratégicos de TIC", "management:objective-list"),),
    local_item="planning-objectives",
)
_route("management", "decision-list", "decisions")
_route("management", "decision-create", "decisions", "Nova decisão")
_route("management", "decision-detail", "decisions", "Decisão", label_source="decision.title")
_route("management", "decision-edit", "decisions", "Editar decisão")
_route("management", "organization", "organization")
_route("management", "governance-profile-edit", "organization", "Editar perfil institucional")
_route("management", "governance-body-create", "organization", "Nova instância de governança")
_route("management", "governance-body-edit", "organization", "Editar instância de governança")
_route("management", "guiding-document-list", "guiding_documents")
_route("management", "control-search", "guiding_documents")
_route("management", "guiding-document-create", "guiding_documents", "Novo documento direcionador")
_route(
    "management",
    "guiding-document-detail",
    "guiding_documents",
    "Documento direcionador",
    label_source="item.code",
)
_route("management", "guiding-document-edit", "guiding_documents", "Editar documento")
_route("management", "guiding-document-revision-create", "guiding_documents", "Nova revisão")
_route("management", "guiding-document-revision-edit", "guiding_documents", "Editar revisão")
_route(
    "management",
    "institutional-objective-create",
    "guiding_documents",
    "Novo Objetivo Estratégico Institucional",
)
_route(
    "management",
    "institutional-objective-edit",
    "guiding_documents",
    "Editar Objetivo Estratégico Institucional",
)
_route(
    "management",
    "institutional-objective-delete",
    "guiding_documents",
    "Excluir Objetivo Estratégico Institucional",
)
_route(
    "management",
    "institutional-theme-create",
    "guiding_documents",
    "Novo tema estratégico do PEI",
)
_route(
    "management",
    "institutional-theme-edit",
    "guiding_documents",
    "Editar tema estratégico do PEI",
)
_route(
    "management",
    "institutional-theme-delete",
    "guiding_documents",
    "Excluir tema estratégico do PEI",
)
_route(
    "management",
    "institutional-target-create",
    "guiding_documents",
    "Nova meta anual de indicador do PEI",
)
_route(
    "management",
    "institutional-target-edit",
    "guiding_documents",
    "Editar meta anual de indicador do PEI",
)
_route(
    "management",
    "institutional-target-delete",
    "guiding_documents",
    "Excluir meta anual de indicador do PEI",
)
_routes(
    "management",
    "guiding_documents",
    (
        "guiding-document-revision-submit",
        "guiding-document-revision-return",
        "guiding-document-revision-approve",
        "guiding-document-revision-reassign",
        "guiding-document-revision-revoke",
        "guiding-document-revision-download",
    ),
)

_route("management", "risk-list", "risks")
_route("management", "risk-create", "risks", "Novo risco")
_route("management", "risk-detail", "risks", "Risco", label_source="risk.title")
_route("management", "risk-edit", "risks", "Editar risco")
_route("management", "risk-policy-list", "risks", "Políticas de risco")
_route("management", "risk-policy-create", "risks", "Nova política")
_route("management", "risk-policy-edit", "risks", "Editar política")
_route("management", "risk-policy-approve", "risks", "Aprovar política")
_route("management", "indicator-list", "indicators")
_route("management", "indicator-create", "indicators", "Novo indicador")
_route("management", "indicator-detail", "indicators", "Indicador", label_source="indicator.name")
_indicator_parent = BreadcrumbSpec(
    "Indicador",
    "management:indicator-detail",
    label_source="indicator.name",
    url_arg_sources=("indicator.pk",),
)
_route(
    "management",
    "indicator-edit",
    "indicators",
    "Editar indicador",
    context_parents=(_indicator_parent,),
)
_route(
    "management",
    "measurement-create",
    "indicators",
    "Nova medição",
    context_parents=(_indicator_parent,),
)
_route(
    "management",
    "measurement-edit",
    "indicators",
    "Medição",
    label_source="navigation_measurement_label",
    context_parents=(_indicator_parent,),
)
_routes(
    "management",
    "indicators",
    (
        "measurement-submit",
        "measurement-return",
        "measurement-approve",
        "measurement-reassign",
    ),
)
_route("management", "change-list", "changes")
_route("management", "change-create", "changes", "Nova avaliação de mudança")
_route("management", "change-detail", "changes", "Mudança", label_source="change.title")
_route("management", "change-edit", "changes", "Editar mudança")
_routes(
    "management",
    "changes",
    ("change-assess", "change-return", "change-decide", "change-reassign", "change-close"),
)
_route("management", "continuity-list", "continuity")
_route("management", "continuity-create", "continuity", "Novo plano")
_route("management", "continuity-detail", "continuity", "Plano", label_source="plan.title")
_continuity_parent = BreadcrumbSpec(
    "Plano",
    "management:continuity-detail",
    label_source="plan.title",
    url_arg_sources=("plan.pk",),
)
_route(
    "management",
    "continuity-edit",
    "continuity",
    "Editar plano",
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-create",
    "continuity",
    "Novo exercício",
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-edit",
    "continuity",
    "Exercício",
    label_source="navigation_exercise_label",
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-complete",
    "continuity",
    "Exercício",
    label_source="navigation_exercise_label",
    context_parents=(_continuity_parent,),
)
_routes(
    "management",
    "continuity",
    (
        "continuity-submit",
        "continuity-return",
        "continuity-approve",
        "continuity-reassign",
        "continuity-exercise-cancel",
        "continuity-retire",
    ),
)
_route("management", "supplier-evaluation-list", "supplier-performance")
_route(
    "management",
    "supplier-evaluation-create",
    "supplier-performance",
    "Nova avaliação",
)
_route(
    "management",
    "supplier-evaluation-edit",
    "supplier-performance",
    "Editar avaliação",
)
_route(
    "management",
    "supplier-evaluation-detail",
    "supplier-performance",
    "Avaliação",
    label_source="evaluation.supplier.legal_name",
)
_routes(
    "management",
    "supplier-performance",
    (
        "supplier-evaluation-submit",
        "supplier-evaluation-return",
        "supplier-evaluation-approve",
        "supplier-evaluation-reassign",
        "supplier-evaluation-complete-action",
    ),
)
_route("management", "topology", "topology")
_route("management", "topology-inventory-list", "topology", "Inventário de topologia")
_route("management", "topology-matrix", "topology", "Matriz consumidor × dependência")
_route("management", "topology-matrix-export", "topology", "Exportar matriz")
_route("management", "topology-graph", "topology")
_route("management", "topology-node-scope", "topology", "Definir unidade", label_source="title")
_route("management", "edge-create", "topology", "Nova relação", label_source="title")
_route("management", "edge-edit", "topology", "Editar relação", label_source="title")
_route("management", "edge-delete", "topology", "Remover relação", label_source="title")

for _item, _route_prefix, _singular, _source in (
    ("services", "service", "Serviço", "service.name"),
    ("products", "product", "Produto", "record.name"),
    ("applications", "application", "Aplicação", "record.name"),
    ("configuration-items", "configuration-item", "Item de configuração", "record.name"),
    ("processes", "process", "Processo", "process.name"),
    ("suppliers", "supplier", "Fornecedor", "supplier.legal_name"),
    ("contracts", "contract", "Contrato", "contract.display_number"),
):
    _route("management", f"{_route_prefix}-list", _item)
    _route(
        "management",
        f"{_route_prefix}-create",
        _item,
        f"Novo {_singular.lower()}",
        label_source="title",
    )
    _route("management", f"{_route_prefix}-detail", _item, _singular, label_source=_source)
    _route(
        "management",
        f"{_route_prefix}-edit",
        _item,
        f"Editar {_singular.lower()}",
        label_source="title",
    )

_contract_parent = BreadcrumbSpec(
    "Contrato",
    "management:contract-detail",
    label_source="contract.display_number",
    url_arg_sources=("contract.pk",),
)
_route(
    "management",
    "contract-edit",
    "contracts",
    "Editar contrato",
    context_parents=(_contract_parent,),
)

_routes(
    "management",
    "contracts",
    (
        "instrument-create",
        "assignment-create",
        "financial-create",
        "obligation-create",
        "contract-review-create",
        "contract-review-edit",
        "contract-review-submit",
        "contract-review-return",
        "contract-review-approve",
        "contract-review-reassign",
        "export-create",
    ),
)
for _route_name, _label in (
    ("instrument-create", "Adicionar instrumento"),
    ("assignment-create", "Adicionar responsável"),
    ("financial-create", "Adicionar lançamento financeiro"),
    ("obligation-create", "Adicionar obrigação"),
    ("instrument-edit", "Editar instrumento"),
    ("assignment-edit", "Editar responsável"),
    ("financial-edit", "Editar lançamento financeiro"),
    ("obligation-edit", "Atualizar cumprimento da obrigação"),
    ("contract-review-create", "Nova fiscalização mensal"),
    ("contract-review-edit", "Editar fiscalização mensal"),
    ("export-create", "Exportar contratos"),
):
    _route(
        "management",
        _route_name,
        "contracts",
        _label,
        local_item=("contract-reviews" if _route_name.startswith("contract-review") else "contracts"),
        context_parents=(_contract_parent,),
    )
_route(
    "management",
    "contract-review-list",
    "contracts",
    "Fiscalizações",
    local_item="contract-reviews",
)
_route(
    "management",
    "contract-review-edit",
    "contracts",
    "Fiscalização",
    label_source="navigation_review_label",
    local_item="contract-reviews",
    context_parents=(_contract_parent,),
)
for _route_name in (
    "contract-review-submit",
    "contract-review-return",
    "contract-review-approve",
    "contract-review-reassign",
):
    _route("management", _route_name, "contracts", local_item="contract-reviews")
_route("management", "export-list", "exports", "Contratos")
_route(
    "management",
    "export-detail",
    "exports",
    "Exportação de contratos",
    parents=(("Contratos", "management:export-list"),),
)
_route("management", "export-download", "exports")

_route("management", "publication-list", "publications")
_route(
    "management",
    "publication-source-list",
    "publications",
    "Preparar conteúdo",
    local_item="publication-sources",
)
_route("management", "publication-prepare", "publications", "Preparar publicação")
_route("management", "publication-detail", "publications", "Publicação", label_source="publication.title")
_routes(
    "management",
    "publications",
    (
        "publication-submit",
        "publication-return",
        "publication-approve",
        "publication-reassign",
        "publication-withdraw",
        "publication-plan-preview-download",
    ),
)
_route("management", "page-list", "pages")
_route("management", "page-create", "pages", "Nova página")
_route("management", "page-edit", "pages", "Editar página")
_route("management", "import-list", "imports")
_route("management", "import-upload", "imports", "Nova importação", label_source="title")
_route("management", "import-detail", "imports", "Importação", label_source="batch.original_name")
_route("management", "import-confirm", "imports")
_route("management", "scf-import-upload", "imports", "Importar Catálogo SCF", label_source="title")
_route(
    "management",
    "scf-import-detail",
    "imports",
    "Importação do Catálogo SCF",
    label_source="batch.original_name",
)
_route("management", "scf-import-confirm", "imports")
_route("management", "job-list", "jobs")
_route("management", "job-detail", "jobs", "Detalhe do trabalho")
_route("management", "job-retry", "jobs")
_route("management", "settings-overview", "settings-overview")
_route("management", "module-settings", "settings-modules")
_route("management", "user-list", "settings-users")
_route("management", "user-detail", "settings-users", "Usuário", label_source="managed_user.username")
_route("management", "responsible-create", "settings-users", "Novo usuário")
_route("management", "responsible-edit", "settings-users", "Editar usuário")
_route("management", "access-role-list", "settings-roles")
_route("management", "access-role-create", "settings-roles", "Novo papel")
_route("management", "access-role-detail", "settings-roles", "Papel", label_source="access_role.name")
_route("management", "access-role-edit", "settings-roles", "Editar papel")
_route("management", "access-role-clone", "settings-roles", "Clonar papel")
_route("management", "access-role-deactivate", "settings-roles")
_route("management", "segregation-rule-list", "settings-roles", "Matriz de segregação")
_route("management", "segregation-rule-create", "settings-roles", "Nova incompatibilidade")
_route("management", "segregation-rule-edit", "settings-roles", "Editar incompatibilidade")
_route("management", "segregation-rule-delete", "settings-roles")
_route("management", "role-assignment-create", "settings-users", "Nova atribuição de papel")
_route("management", "role-assignment-edit", "settings-users", "Editar atribuição de papel")
_route("management", "role-assignment-delete", "settings-users")
_route("management", "unit-list", "settings-units")
_route("management", "reference-data", "settings-units")
_route("management", "unit-create", "settings-units", "Nova unidade")
_route("management", "unit-edit", "settings-units", "Editar unidade")
_route("management", "integration-list", "integrations")
_route("management", "integration-create", "integrations", "Nova integração")
_route("management", "integration-edit", "integrations", "Editar integração")
_routes(
    "management",
    "integrations",
    (
        "integration-sync",
        "integration-test",
        "integration-mapping-detail",
        "integration-reconcile",
    ),
)
_route("management", "reference-value-list", "reference-values")
for _route_name, _label in (
    ("reference-value-create", "Novo valor de seleção"),
    ("reference-value-edit", "Editar valor de seleção"),
):
    _route("management", _route_name, "reference-values", _label)
_route("management", "audit-list", "audit")

_route("compliance", "catalog-list", "guiding_documents", "Catálogo SCF")
_route(
    "compliance",
    "catalog-detail",
    "guiding_documents",
    "Catálogo SCF",
    label_source="release.version",
    label_prefix="SCF ",
    parents=(("Catálogo SCF", "compliance:catalog-list"),),
)
_route(
    "compliance",
    "control-detail",
    "guiding_documents",
    "Controle SCF",
    label_source="control.code",
    parents=(("Catálogo SCF", "compliance:catalog-list"),),
)

_route("compliance", "effective-control-list", "compliance-programs", "Controles efetivos")
_route("compliance", "tracking-list", "compliance-findings", "Pendências de conformidade")
_route("compliance", "program-list", "compliance-programs")
_route("compliance", "program-create", "compliance-programs", "Novo programa")
_route("compliance", "program-detail", "compliance-programs", "Programa", label_source="program.code")
_route("compliance", "program-edit", "compliance-programs", "Editar programa")
_route("compliance", "program-archive", "compliance-programs")
_program_parent = BreadcrumbSpec(
    "Programa",
    "compliance:program-detail",
    label_source="program.code",
    url_arg_sources=("program.pk",),
)
_route(
    "compliance",
    "program-edit",
    "compliance-programs",
    "Editar programa",
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "baseline-create",
    "compliance-programs",
    "Nova revisão",
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "baseline-detail",
    "compliance-programs",
    "Linha de base",
    label_source="baseline.revision",
    label_prefix="Linha de base r",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="baseline.program.code",
            url_arg_sources=("baseline.program_id",),
        ),
    ),
)
_routes(
    "compliance",
    "compliance-programs",
    (
        "baseline-add-requirement",
        "baseline-remove-requirement",
        "baseline-add-direct",
        "baseline-remove-direct",
        "baseline-defaults",
        "baseline-activate",
        "control-responsibility-add",
        "control-responsibility-remove",
        "exception-decide",
    ),
)
_route(
    "compliance", "program-control-edit", "compliance-programs", "Configurar controle", label_source="title"
)
_route("compliance", "control-test-create", "compliance-programs", "Novo teste", label_source="title")
_route("compliance", "exception-create", "compliance-programs", "Nova exceção", label_source="title")

_route("compliance", "campaign-list", "compliance-campaigns")
_route(
    "compliance",
    "campaign-create",
    "compliance-campaigns",
    "Nova campanha",
    context_parents=(_program_parent,),
)
_route("compliance", "program-control-search", "compliance-campaigns")
_route(
    "compliance",
    "campaign-detail",
    "compliance-campaigns",
    "Campanha",
    label_source="campaign.name",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="campaign.program.code",
            url_arg_sources=("campaign.program_id",),
        ),
        BreadcrumbSpec(
            "Linha de base",
            "compliance:baseline-detail",
            label_source="campaign.baseline.revision",
            label_prefix="Linha de base r",
            url_arg_sources=("campaign.baseline_id",),
        ),
    ),
)
_route("compliance", "campaign-cancel", "compliance-campaigns")
_route("compliance", "assessment-list", "compliance-assessments")
_route(
    "compliance",
    "assessment-detail",
    "compliance-assessments",
    "Avaliação",
    label_source="assessment.program_control.control.code",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="assessment.campaign.program.code",
            url_arg_sources=("assessment.campaign.program_id",),
        ),
        BreadcrumbSpec(
            "Linha de base",
            "compliance:baseline-detail",
            label_source="assessment.campaign.baseline.revision",
            label_prefix="Linha de base r",
            url_arg_sources=("assessment.campaign.baseline_id",),
        ),
        BreadcrumbSpec(
            "Campanha",
            "compliance:campaign-detail",
            label_source="assessment.campaign.name",
            url_arg_sources=("assessment.campaign_id",),
        ),
    ),
)
_route(
    "compliance",
    "assessment-execute",
    "compliance-assessments",
    "Executar avaliação",
    label_source="assessment.program_control.control.code",
    label_prefix="Executar ",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="assessment.campaign.program.code",
            url_arg_sources=("assessment.campaign.program_id",),
        ),
        BreadcrumbSpec(
            "Linha de base",
            "compliance:baseline-detail",
            label_source="assessment.campaign.baseline.revision",
            label_prefix="Linha de base r",
            url_arg_sources=("assessment.campaign.baseline_id",),
        ),
        BreadcrumbSpec(
            "Campanha",
            "compliance:campaign-detail",
            label_source="assessment.campaign.name",
            url_arg_sources=("assessment.campaign_id",),
        ),
    ),
)
_routes(
    "compliance",
    "compliance-assessments",
    ("assessment-add-test", "assessment-submit", "assessment-review"),
)
_route("compliance", "evidence-list", "compliance-evidence")
_routes(
    "compliance",
    "compliance-evidence",
    ("evidence-upload", "evidence-download", "evidence-remove"),
)

_route("compliance", "external-audit-engagement-list", "compliance-external-audits")
_route(
    "compliance",
    "external-audit-engagement-create",
    "compliance-external-audits",
    "Nova auditoria externa",
    label_source="title",
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "external-audit-engagement-detail",
    "compliance-external-audits",
    "Auditoria externa",
    label_source="engagement.reference",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="engagement.program.code",
            url_arg_sources=("engagement.program_id",),
        ),
    ),
)
_route("compliance", "external-audit-engagement-close", "compliance-external-audits")
_external_audit_parent = BreadcrumbSpec(
    "Auditoria",
    "compliance:external-audit-engagement-detail",
    label_source="engagement.reference",
    url_arg_sources=("engagement.pk",),
)
_external_audit_program_parent = BreadcrumbSpec(
    "Programa",
    "compliance:program-detail",
    label_source="engagement.program.code",
    url_arg_sources=("engagement.program_id",),
)
_route(
    "compliance",
    "external-audit-diligence-create",
    "compliance-external-audits",
    "Nova diligência",
    label_source="title",
    context_parents=(_external_audit_program_parent, _external_audit_parent),
)
_route(
    "compliance",
    "external-audit-diligence-detail",
    "compliance-external-audits",
    "Diligência",
    label_source="diligence.reference",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="diligence.engagement.program.code",
            url_arg_sources=("diligence.engagement.program_id",),
        ),
        BreadcrumbSpec(
            "Auditoria",
            "compliance:external-audit-engagement-detail",
            label_source="diligence.engagement.reference",
            url_arg_sources=("diligence.engagement_id",),
        ),
    ),
)
_route(
    "compliance",
    "external-audit-diligence-extension-request",
    "compliance-external-audits",
    "Solicitar prorrogação",
    label_source="title",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="diligence.engagement.program.code",
            url_arg_sources=("diligence.engagement.program_id",),
        ),
        BreadcrumbSpec(
            "Auditoria",
            "compliance:external-audit-engagement-detail",
            label_source="diligence.engagement.reference",
            url_arg_sources=("diligence.engagement_id",),
        ),
        BreadcrumbSpec(
            "Diligência",
            "compliance:external-audit-diligence-detail",
            label_source="diligence.reference",
            url_arg_sources=("diligence.pk",),
        ),
    ),
)
_routes(
    "compliance",
    "compliance-external-audits",
    (
        "external-audit-diligence-artifact-upload",
        "external-audit-diligence-artifact-download",
        "external-audit-diligence-response-submit",
        "external-audit-diligence-response-send",
        "external-audit-diligence-response-review",
        "external-audit-diligence-extension-decide",
        "external-audit-diligence-close",
    ),
)
_route("compliance", "external-report-list", "compliance-external-reports")
_route(
    "compliance",
    "external-report-create",
    "compliance-external-reports",
    "Novo relatório recebido",
    label_source="title",
    context_parents=(_external_audit_program_parent, _external_audit_parent),
)
_route(
    "compliance",
    "external-report-detail",
    "compliance-external-reports",
    "Relatório recebido",
    label_source="report.reference",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="report.program.code",
            url_arg_sources=("report.program_id",),
        ),
        BreadcrumbSpec(
            "Auditoria",
            "compliance:external-audit-engagement-detail",
            label_source="report.engagement.reference",
            url_arg_sources=("report.engagement_id",),
        ),
    ),
)
_routes(
    "compliance",
    "compliance-external-reports",
    ("external-report-download", "external-finding-create"),
)
_route(
    "compliance",
    "external-finding-create",
    "compliance-external-reports",
    "Novo achado",
    label_source="title",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="report.program.code",
            url_arg_sources=("report.program_id",),
        ),
        BreadcrumbSpec(
            "Auditoria",
            "compliance:external-audit-engagement-detail",
            label_source="report.engagement.reference",
            url_arg_sources=("report.engagement_id",),
        ),
        BreadcrumbSpec(
            "Relatório",
            "compliance:external-report-detail",
            label_source="report.reference",
            url_arg_sources=("report.pk",),
        ),
    ),
)

_route("compliance", "finding-list", "compliance-findings")
_route(
    "compliance",
    "finding-detail",
    "compliance-findings",
    "Achado",
    label_source="finding.title",
    context_parents=(
        BreadcrumbSpec(
            "Programa",
            "compliance:program-detail",
            label_source="finding.program.code",
            url_arg_sources=("finding.program_id",),
        ),
        BreadcrumbSpec(
            "Auditoria",
            "compliance:external-audit-engagement-detail",
            label_source="finding.external_report.engagement.reference",
            url_arg_sources=("finding.external_report.engagement_id",),
        ),
        BreadcrumbSpec(
            "Relatório",
            "compliance:external-report-detail",
            label_source="finding.external_report.reference",
            url_arg_sources=("finding.external_report_id",),
        ),
    ),
)
_finding_parent = BreadcrumbSpec(
    "Achado",
    "compliance:finding-detail",
    label_source="finding.title",
    url_arg_sources=("finding.pk",),
)
_route(
    "compliance",
    "finding-reassess",
    "compliance-campaigns",
    "Reavaliar controle",
    context_parents=(_program_parent, _finding_parent),
)
_finding_program_parent = BreadcrumbSpec(
    "Programa",
    "compliance:program-detail",
    label_source="finding.program.code",
    url_arg_sources=("finding.program_id",),
)
_finding_audit_parent = BreadcrumbSpec(
    "Auditoria",
    "compliance:external-audit-engagement-detail",
    label_source="finding.external_report.engagement.reference",
    url_arg_sources=("finding.external_report.engagement_id",),
)
_finding_report_parent = BreadcrumbSpec(
    "Relatório",
    "compliance:external-report-detail",
    label_source="finding.external_report.reference",
    url_arg_sources=("finding.external_report_id",),
)
_route(
    "compliance",
    "finding-edit",
    "compliance-findings",
    "Editar achado",
    label_source="title",
    context_parents=(
        _finding_program_parent,
        _finding_audit_parent,
        _finding_report_parent,
        _finding_parent,
    ),
)
_route(
    "compliance",
    "finding-action-create",
    "compliance-findings",
    "Nova providência",
    label_source="title",
    context_parents=(
        _finding_program_parent,
        _finding_audit_parent,
        _finding_report_parent,
        _finding_parent,
    ),
)
_route(
    "compliance",
    "finding-deadline-extension-request",
    "compliance-findings",
    "Solicitar prorrogação",
    label_source="title",
    context_parents=(
        _finding_program_parent,
        _finding_audit_parent,
        _finding_report_parent,
        _finding_parent,
    ),
)
_routes(
    "compliance",
    "compliance-findings",
    (
        "finding-link-risks",
        "finding-action-move",
        "finding-action-evidence-upload",
        "finding-action-evidence-remove",
        "finding-response-submit",
        "finding-response-send",
        "finding-response-review",
        "finding-deadline-extension-decide",
    ),
)
_route("compliance", "report-list", "exports", "Conformidade", local_item="compliance-reports")
_route(
    "compliance",
    "report-request",
    "exports",
    "Nova exportação",
    label_source="title",
    local_item="compliance-reports",
    parents=(("Conformidade", "compliance:report-list"),),
    context_parents=(_program_parent,),
)
_route("compliance", "report-download", "exports", local_item="compliance-reports")


def sidebar_navigation(state, *, global_capabilities, compliance_access, availability=None):
    from core.module_access import ModuleAvailability

    availability = availability or ModuleAvailability()
    sections = []
    for section, label in SECTIONS.items():
        links = []
        for item in ITEMS.values():
            if item.section != section or not item.icon or item.key == "applications":
                continue
            if item.area == "compliance" and not compliance_access:
                continue
            if item.global_capabilities and not set(item.global_capabilities).intersection(
                global_capabilities
            ):
                continue
            url = availability.destination(item.key, compliance_access=compliance_access)
            if not url:
                continue
            links.append(
                {
                    "key": item.key,
                    "label": item.label,
                    "url": url,
                    "icon": item.icon,
                    "active": state["item"] == item.key or bool(item.area and state["area"] == item.area),
                }
            )
        if links:
            sections.append(
                {
                    "key": section,
                    "label": label,
                    "items": links,
                    "active": state["section"] == section,
                }
            )
    return sections


def _empty_state() -> dict[str, object]:
    return {
        "section": "",
        "area": "",
        "branch": "",
        "item": "",
        "local_item": "",
        "local_navigation": {},
        "breadcrumbs": [],
    }


LOCAL_ITEMS = {
    "compliance-reports": NavigationItem("compliance-reports", "Conformidade", "compliance:report-list"),
    "planning-objectives": NavigationItem(
        "planning-objectives", "Objetivos Estratégicos de TIC", "management:objective-list"
    ),
    "contract-reviews": NavigationItem(
        "contract-reviews", "Fiscalizações", "management:contract-review-list"
    ),
    "publication-sources": NavigationItem(
        "publication-sources", "Preparar conteúdo", "management:publication-source-list"
    ),
}


def _local_link(
    key: str,
    *,
    active: bool,
    item_key: str | None = None,
    label: str | None = None,
    mobile_current: bool | None = None,
) -> dict[str, object]:
    item_key = item_key or key
    item = ITEMS[item_key] if item_key in ITEMS else LOCAL_ITEMS[item_key]
    return {
        "key": key,
        "label": label or item.label,
        "url": reverse(item.url_name),
        "active": active,
        "mobile_current": active if mobile_current is None else mobile_current,
    }


def _local_navigation(state: dict[str, object], *, compliance_access: bool) -> dict[str, object]:
    item = str(state["item"])
    local_item = str(state["local_item"])
    area = str(state["area"])
    branch = str(state["branch"])

    if item == "exports":
        primary = [
            _local_link("exports", label="Contratos", active=local_item == "exports"),
        ]
        if compliance_access:
            primary.append(_local_link("compliance-reports", active=local_item == "compliance-reports"))
        return {"label": ITEMS[item].label, "primary": primary if len(primary) > 1 else [], "secondary": []}

    if item == "planning":
        return {
            "label": "Planejamento",
            "primary": [
                _local_link(
                    "planning-cycles",
                    item_key="planning",
                    label="Ciclos e planos",
                    active=local_item == "planning-cycles",
                ),
                _local_link("planning-objectives", active=local_item == "planning-objectives"),
            ],
            "secondary": [],
        }

    if area == "compliance":
        local_labels = {
            "compliance-external-audits": "Auditorias",
        }
        secondary = [
            _local_link(entry.key, label=local_labels.get(entry.key), active=local_item == entry.key)
            for entry in ITEMS.values()
            if entry.area == area and entry.branch == branch and branch
        ]
        if len(secondary) < 2:
            secondary = []
        branch_items = {
            "compliance-assessment": "compliance-campaigns",
            "compliance-external-audit": "compliance-external-audits",
            "compliance-results": "compliance-findings",
        }
        primary = [
            _local_link(
                "compliance-programs",
                label="Programas",
                active=local_item == "compliance-programs",
            ),
        ]
        for key, item_key in branch_items.items():
            primary.append(
                _local_link(
                    key,
                    item_key=item_key,
                    label=BRANCHES[key],
                    active=branch == key,
                    mobile_current=branch == key and not secondary,
                )
            )
        return {"label": AREAS[area][0], "primary": primary, "secondary": secondary}

    if item in {"contracts", "publications"}:
        child = "contract-reviews" if item == "contracts" else "publication-sources"
        return {
            "label": ITEMS[item].label,
            "primary": [
                _local_link(item, active=local_item != child),
                _local_link(child, active=local_item == child),
            ],
            "secondary": [],
        }
    return {}


def management_navigation_state(request, *, compliance_access: bool = False) -> dict[str, object]:
    resolver_match = getattr(request, "resolver_match", None)
    if resolver_match is None:
        return _empty_state()
    owner = ROUTES.get((resolver_match.namespace or "", resolver_match.url_name or ""))
    if owner is None:
        return _empty_state()

    item = ITEMS[owner.item]
    state = {
        "section": item.section or "",
        "area": item.area or "",
        "branch": item.branch or "",
        "item": item.key,
        "local_item": owner.local_item or item.key,
        "local_navigation": {},
        "breadcrumbs": [],
    }
    if item.key == "dashboard":
        return state

    breadcrumbs: list[dict[str, str | bool]] = [
        {"label": "Área de gestão", "url": reverse("management:dashboard")}
    ]
    if item.section:
        breadcrumbs.append({"label": SECTIONS[item.section]})

    if item.area:
        area_label, area_url_name = AREAS[item.area]
        breadcrumbs.append({"label": area_label, "url": reverse(area_url_name)})

    if item.branch:
        breadcrumbs.append({"label": BRANCHES[item.branch]})

    if owner.current_label is None:
        breadcrumbs.append({"label": item.label, "current": True})
    else:
        breadcrumbs.append({"label": item.label, "url": reverse(item.url_name)})
        for parent_label, parent_url_name in owner.parents:
            breadcrumbs.append({"label": parent_label, "url": reverse(parent_url_name)})
        for parent in owner.context_parents:
            breadcrumbs.append(
                {
                    "label": parent.label,
                    "label_source": parent.label_source,
                    "label_prefix": parent.label_prefix,
                    "url_name": parent.url_name,
                    "url_arg_sources": parent.url_arg_sources,
                    "url_query": parent.url_query,
                    "skip_if_missing": True,
                }
            )
        current = {"label": owner.current_label, "current": True}
        if owner.label_source:
            current["label_source"] = owner.label_source
        if owner.label_prefix:
            current["label_prefix"] = owner.label_prefix
        breadcrumbs.append(current)

    state["breadcrumbs"] = breadcrumbs
    state["local_navigation"] = _local_navigation(state, compliance_access=compliance_access)
    availability = getattr(request, "module_availability", None)
    if availability is not None:
        from core.module_access import MODULES

        local = state["local_navigation"]
        for level in ("primary", "secondary"):
            visible = []
            for link in local.get(level, []):
                key = {
                    "exports": "exports-contracts",
                    "contracts": "contracts-register",
                    "publications": "publications-register",
                }.get(link["key"], link["key"])
                url = (
                    availability.destination(key, compliance_access=compliance_access)
                    if key in MODULES
                    else link["url"]
                )
                if url and availability.url_enabled(url):
                    visible.append({**link, "url": url})
            local[level] = visible
    return state


for _pdca_route in (
    "planning-pdca",
    "planning-baseline-create",
    "planning-copy-controls",
    "planning-authorization-request",
    "planning-authorization-decide",
    "planning-review-create",
    "planning-review-edit",
    "planning-improvement-create",
    "planning-improvement-verify",
):
    _route("management", _pdca_route, "planning", current_label="PDCA e compromissos")


for _grc_route, _grc_label in (
    ("risk-program", "Programa institucional"),
    ("risk-admit", "Incluir no programa institucional"),
    ("risk-treatment", "Tratamento do risco"),
    ("risk-referral-download", "Documento de deliberação"),
    ("grc-report-list", "Relatórios periódicos de TI"),
    ("grc-profile-edit", "Configurar modelo de relatório"),
    ("grc-report-create", "Preparar relatório"),
    ("grc-report-edit", "Editar relatório"),
    ("grc-report-detail", "Relatório periódico"),
    ("grc-report-download", "Arquivo do relatório"),
    ("grc-report-action", "Acompanhar relatório"),
    ("grc-correspondence-download", "Documento de comunicação"),
):
    _route("management", _grc_route, "risks", current_label=_grc_label)

_route("compliance", "test-revisions", "compliance", current_label="Revisões do procedimento")
_route("compliance", "finding-disposition", "compliance", current_label="Destinação do achado")
_route("compliance", "assessment-rta", "compliance", current_label="Relatório de testes de auditoria")

for _ppm_route in ("ppm-dashboard", "ppm-create", "ppm-detail", "ppm-edit", "ppm-action"):
    _route("management", _ppm_route, "projects", current_label="Programas e portfólios")

for _release_route in ("release-list", "release-workspace", "release-record", "release-detail", "release-create", "release-edit", "release-action", "release-version-create", "release-version-edit", "release-version-download", "release-project-create"):
    _route("management", _release_route, "releases", current_label="Versões e releases")
