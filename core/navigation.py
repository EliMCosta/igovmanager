from __future__ import annotations

from dataclasses import dataclass

from django.urls import reverse


@dataclass(frozen=True)
class NavigationItem:
    key: str
    label: str
    url_name: str
    section: str | None = None
    area: str | None = None
    branch: str | None = None


@dataclass(frozen=True)
class RouteOwner:
    item: str
    current_label: str | None = None
    label_source: str | None = None
    label_prefix: str = ""
    parents: tuple[tuple[str, str], ...] = ()


SECTIONS = {
    "governance": "Governança",
    "management": "Gestão",
    "portfolio": "Portfólio",
    "operation": "Operação",
    "settings": "Configurações",
}

AREAS = {
    "compliance": ("Conformidade", "compliance:compliance-dashboard"),
}

BRANCHES = {
    "compliance-assessment": "Avaliação de controles",
    "compliance-external-audit": "Auditoria externa",
    "compliance-results": "Resultados",
}

ITEMS = {
    "dashboard": NavigationItem("dashboard", "Visão geral", "management:dashboard"),
    "tasks": NavigationItem("tasks", "Minhas pendências", "management:task-list"),
    "notifications": NavigationItem("notifications", "Notificações", "management:notification-list"),
    "governance-overview": NavigationItem(
        "governance-overview",
        "Visão da governança",
        "management:governance-dashboard",
        "governance",
    ),
    "objectives": NavigationItem(
        "objectives", "Estratégia e objetivos", "management:objective-list", "governance"
    ),
    "decisions": NavigationItem(
        "decisions", "Decisões e supervisão", "management:decision-list", "governance"
    ),
    "organization": NavigationItem("organization", "Organização", "management:organization", "governance"),
    "normatives": NavigationItem(
        "normatives",
        "Normativos e regulamentos",
        "management:normative-list",
        "governance",
    ),
    "compliance-overview": NavigationItem(
        "compliance-overview",
        "Conformidade",
        "compliance:compliance-dashboard",
        "management",
        "compliance",
    ),
    "compliance-programs": NavigationItem(
        "compliance-programs",
        "Programas e baselines",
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
    "compliance-reports": NavigationItem(
        "compliance-reports",
        "Relatórios gerados",
        "compliance:report-list",
        "management",
        "compliance",
        "compliance-results",
    ),
    "risks": NavigationItem("risks", "Riscos", "management:risk-list", "management"),
    "indicators": NavigationItem(
        "indicators", "Indicadores e IMR", "management:indicator-list", "management"
    ),
    "changes": NavigationItem("changes", "Mudanças", "management:change-list", "management"),
    "continuity": NavigationItem("continuity", "Continuidade", "management:continuity-list", "management"),
    "supplier-performance": NavigationItem(
        "supplier-performance",
        "Desempenho de fornecedores",
        "management:supplier-evaluation-list",
        "management",
    ),
    "topology": NavigationItem("topology", "Topologia e impacto", "management:topology", "management"),
    "services": NavigationItem("services", "Serviços", "management:service-list", "portfolio"),
    "processes": NavigationItem("processes", "Processos", "management:process-list", "portfolio"),
    "suppliers": NavigationItem("suppliers", "Fornecedores", "management:supplier-list", "portfolio"),
    "contracts": NavigationItem("contracts", "Contratos", "management:contract-list", "portfolio"),
    "publications": NavigationItem("publications", "Publicações", "management:publication-list", "operation"),
    "pages": NavigationItem("pages", "Páginas institucionais", "management:page-list", "operation"),
    "imports": NavigationItem("imports", "Importações", "management:import-list", "operation"),
    "exports": NavigationItem("exports", "Exportações", "management:export-list", "operation"),
    "jobs": NavigationItem("jobs", "Fila de erros", "management:job-list", "operation"),
    "audit": NavigationItem("audit", "Auditoria", "management:audit-list", "operation"),
    "settings-overview": NavigationItem(
        "settings-overview", "Visão geral", "management:settings-overview", "settings"
    ),
    "settings-users": NavigationItem(
        "settings-users", "Usuários", "management:user-list", "settings"
    ),
    "settings-roles": NavigationItem(
        "settings-roles", "Papéis e permissões", "management:access-role-list", "settings"
    ),
    "settings-units": NavigationItem(
        "settings-units", "Unidades organizacionais", "management:unit-list", "settings"
    ),
    "integrations": NavigationItem(
        "integrations", "Integrações", "management:integration-list", "settings"
    ),
    "reference-values": NavigationItem(
        "reference-values", "Listas auxiliares", "management:reference-value-list", "settings"
    ),
}

ROUTES: dict[tuple[str, str], RouteOwner] = {}


def _route(
    namespace: str,
    route_name: str,
    item: str,
    current_label: str | None = None,
    *,
    label_source: str | None = None,
    label_prefix: str = "",
    parents: tuple[tuple[str, str], ...] = (),
) -> None:
    ROUTES[(namespace, route_name)] = RouteOwner(
        item,
        current_label,
        label_source,
        label_prefix,
        parents,
    )


def _routes(namespace: str, item: str, route_names: tuple[str, ...]) -> None:
    for route_name in route_names:
        _route(namespace, route_name, item)


_route("management", "dashboard", "dashboard")
_route("management", "task-list", "tasks")
_routes("management", "notifications", ("notification-list", "notification-read"))
_route("management", "notification-list", "notifications")
_route("management", "notification-read", "notifications", "Notificação")

_route("management", "governance-dashboard", "governance-overview")
_route("management", "objective-list", "objectives")
_route("management", "objective-create", "objectives", "Novo objetivo")
_route("management", "objective-detail", "objectives", "Objetivo", label_source="objective.title")
_route("management", "objective-edit", "objectives", "Editar objetivo")
_route("management", "decision-list", "decisions")
_route("management", "decision-create", "decisions", "Nova decisão")
_route("management", "decision-detail", "decisions", "Decisão", label_source="decision.title")
_route("management", "decision-edit", "decisions", "Editar decisão")
_route("management", "organization", "organization")
_route("management", "governance-profile-edit", "organization", "Editar perfil institucional")
_route("management", "governance-body-create", "organization", "Nova instância de governança")
_route("management", "governance-body-edit", "organization", "Editar instância de governança")
_route("management", "normative-list", "normatives")
_route("management", "control-search", "normatives")
_route("management", "normative-create", "normatives", "Novo normativo")
_route("management", "normative-detail", "normatives", "Normativo", label_source="item.code")
_route("management", "normative-edit", "normatives", "Editar normativo")
_route("management", "normative-revision-create", "normatives", "Nova revisão")
_route("management", "normative-revision-edit", "normatives", "Editar revisão")
_routes(
    "management",
    "normatives",
    (
        "normative-revision-submit",
        "normative-revision-return",
        "normative-revision-approve",
        "normative-revision-reassign",
        "normative-revision-revoke",
        "normative-revision-download",
    ),
)

_route("management", "risk-list", "risks")
_route("management", "risk-create", "risks", "Novo risco")
_route("management", "risk-detail", "risks", "Risco", label_source="risk.title")
_route("management", "risk-edit", "risks", "Editar risco")
_route("management", "indicator-list", "indicators")
_route("management", "indicator-create", "indicators", "Novo indicador")
_route("management", "indicator-detail", "indicators", "Indicador", label_source="indicator.name")
_route("management", "indicator-edit", "indicators", "Editar indicador")
_route("management", "measurement-create", "indicators", "Nova medição")
_route("management", "measurement-edit", "indicators", "Editar medição")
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
_route("management", "continuity-edit", "continuity", "Editar plano")
_route("management", "continuity-exercise-create", "continuity", "Novo exercício")
_route("management", "continuity-exercise-edit", "continuity", "Editar exercício")
_route("management", "continuity-exercise-complete", "continuity", "Concluir exercício")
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
_route("management", "topology-matrix", "topology", "Matriz consumidor × dependência")
_route("management", "topology-matrix-export", "topology", "Exportar matriz")
_route("management", "topology-graph", "topology")
_route("management", "topology-node-scope", "topology", "Definir unidade", label_source="title")
_route("management", "edge-create", "topology", "Nova relação", label_source="title")
_route("management", "edge-edit", "topology", "Editar relação", label_source="title")
_route("management", "edge-delete", "topology", "Remover relação", label_source="title")

for _item, _route_prefix, _singular, _source in (
    ("services", "service", "Serviço", "service.name"),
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
        "export-download",
    ),
)
for _route_name, _label in (
    ("instrument-create", "Adicionar instrumento"),
    ("assignment-create", "Adicionar responsável"),
    ("financial-create", "Adicionar lançamento financeiro"),
    ("obligation-create", "Adicionar obrigação"),
    ("contract-review-create", "Nova fiscalização mensal"),
    ("contract-review-edit", "Editar fiscalização mensal"),
    ("export-create", "Exportar contratos"),
):
    _route("management", _route_name, "contracts", _label)
_route("management", "export-list", "exports")
_route("management", "export-detail", "exports", "Exportação de contratos")

_route("management", "publication-list", "publications")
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

_route("compliance", "catalog-list", "normatives", "Catálogo SCF")
_route(
    "compliance",
    "catalog-detail",
    "normatives",
    "Catálogo SCF",
    label_source="release.version",
    label_prefix="SCF ",
    parents=(("Catálogo SCF", "compliance:catalog-list"),),
)
_route(
    "compliance",
    "control-detail",
    "normatives",
    "Controle SCF",
    label_source="control.code",
    parents=(("Catálogo SCF", "compliance:catalog-list"),),
)

_route("compliance", "compliance-dashboard", "compliance-overview")
_route("compliance", "program-list", "compliance-programs")
_route("compliance", "program-create", "compliance-programs", "Novo programa")
_route("compliance", "program-detail", "compliance-programs", "Programa", label_source="program.code")
_route("compliance", "program-edit", "compliance-programs", "Editar programa")
_route("compliance", "program-archive", "compliance-programs")
_route("compliance", "baseline-create", "compliance-programs", "Nova revisão", label_source="title")
_route(
    "compliance",
    "baseline-detail",
    "compliance-programs",
    "Baseline",
    label_source="baseline.revision",
    label_prefix="Baseline r",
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
_route("compliance", "campaign-create", "compliance-campaigns", "Nova campanha", label_source="title")
_route("compliance", "program-control-search", "compliance-campaigns")
_route("compliance", "campaign-detail", "compliance-campaigns", "Campanha", label_source="campaign.name")
_route("compliance", "campaign-cancel", "compliance-campaigns")
_route("compliance", "assessment-list", "compliance-assessments")
_route(
    "compliance",
    "assessment-detail",
    "compliance-assessments",
    "Avaliação",
    label_source="assessment.program_control.control.code",
)
_route(
    "compliance",
    "assessment-execute",
    "compliance-assessments",
    "Executar avaliação",
    label_source="assessment.program_control.control.code",
    label_prefix="Executar ",
)
_routes(
    "compliance",
    "compliance-assessments",
    ("assessment-submit", "assessment-review"),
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
)
_route(
    "compliance",
    "external-audit-engagement-detail",
    "compliance-external-audits",
    "Auditoria externa",
    label_source="engagement.reference",
)
_route("compliance", "external-audit-engagement-close", "compliance-external-audits")
_route(
    "compliance",
    "external-audit-diligence-create",
    "compliance-external-audits",
    "Nova diligência",
    label_source="title",
)
_route(
    "compliance",
    "external-audit-diligence-detail",
    "compliance-external-audits",
    "Diligência",
    label_source="diligence.reference",
)
_route(
    "compliance",
    "external-audit-diligence-extension-request",
    "compliance-external-audits",
    "Solicitar prorrogação",
    label_source="title",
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
)
_route(
    "compliance",
    "external-report-detail",
    "compliance-external-reports",
    "Relatório recebido",
    label_source="report.reference",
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
)

_route("compliance", "finding-list", "compliance-findings")
_route("compliance", "finding-detail", "compliance-findings", "Achado", label_source="finding.title")
_route("compliance", "finding-edit", "compliance-findings", "Editar achado", label_source="title")
_route("compliance", "finding-action-create", "compliance-findings", "Nova providência", label_source="title")
_route(
    "compliance",
    "finding-deadline-extension-request",
    "compliance-findings",
    "Solicitar prorrogação",
    label_source="title",
)
_routes(
    "compliance",
    "compliance-findings",
    (
        "finding-move",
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
_route("compliance", "report-list", "compliance-reports")
_route("compliance", "report-request", "compliance-reports", "Gerar relatório", label_source="title")
_route("compliance", "report-download", "compliance-reports")


def _empty_state() -> dict[str, object]:
    return {
        "section": "",
        "area": "",
        "branch": "",
        "item": "",
        "breadcrumbs": [],
    }


def management_navigation_state(request) -> dict[str, object]:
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
        if item.key == "compliance-overview" and owner.current_label is None:
            breadcrumbs.append({"label": area_label, "current": True})
            state["breadcrumbs"] = breadcrumbs
            return state
        breadcrumbs.append({"label": area_label, "url": reverse(area_url_name)})

    if item.branch:
        breadcrumbs.append({"label": BRANCHES[item.branch]})

    if owner.current_label is None:
        breadcrumbs.append({"label": item.label, "current": True})
    else:
        breadcrumbs.append({"label": item.label, "url": reverse(item.url_name)})
        for parent_label, parent_url_name in owner.parents:
            breadcrumbs.append({"label": parent_label, "url": reverse(parent_url_name)})
        current = {"label": owner.current_label, "current": True}
        if owner.label_source:
            current["label_source"] = owner.label_source
        if owner.label_prefix:
            current["label_prefix"] = owner.label_prefix
        breadcrumbs.append(current)

    state["breadcrumbs"] = breadcrumbs
    return state
