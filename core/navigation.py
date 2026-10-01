from __future__ import annotations

from dataclasses import dataclass, replace
from functools import wraps
from urllib.parse import urlsplit, urlunsplit

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.models import CONFIGURATION_CAPABILITIES, CapabilityCode
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    CapabilityGrants,
    has_action_capability,
    is_configuration_capability,
)


def settings_first_navigation(user, *, grants=None) -> bool:
    """Start configuration-only users at Settings, retaining mixed business roles."""
    grants = grants if grants is not None else CapabilityGrants(user)
    return any(
        grants.allows(capability, "read", global_only=True) for capability in CONFIGURATION_CAPABILITIES
    ) and not any(not is_configuration_capability(code) for code in grants.business)


def current_management_link(link: str) -> str:
    """Resolve immutable planning references without rewriting their signed source."""
    parts = urlsplit(link)
    if parts.scheme or parts.netloc:
        return link
    strategy_prefix = "/manage/governance/strategy/"
    if parts.path.startswith(strategy_prefix):
        path = reverse("management:planning-list") + parts.path.removeprefix(strategy_prefix)
        return urlunsplit(("", "", path, parts.query, parts.fragment))
    prefix = "/manage/governance/planning/"
    if not parts.path.startswith(prefix):
        return link
    suffix = parts.path.removeprefix(prefix)
    segments = suffix.strip("/").split("/")
    if not suffix or segments[0] in {"ict-objectives", "objective-alignments"}:
        base = reverse("management:planning-list")
    else:
        base = reverse("management:planning-tactical-list")
    return urlunsplit(("", "", base + suffix, parts.query, parts.fragment))


@dataclass(frozen=True)
class NavigationItem:
    key: str
    label: str
    url_name: str
    section: str | None = None
    area: str | None = None
    branch: str | None = None
    icon: str = ""
    pinned: bool = False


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
    "governance": gettext_lazy("Governance"),
    "management": gettext_lazy("Management"),
    "portfolio": gettext_lazy("Portfolio"),
    "operation": gettext_lazy("Operation"),
    "settings": gettext_lazy("Settings"),
}

SECTION_ICONS = {
    "governance": "governance",
    "management": "briefcase",
    "portfolio": "chart",
    "operation": "queue",
    "settings": "settings",
}

AREAS = {
    "compliance": (gettext_lazy("Compliance"), "compliance:program-list"),
}

BRANCHES = {
    "compliance-assessment": gettext_lazy("Control assessment"),
    "compliance-external-audit": gettext_lazy("Audit"),
    "compliance-results": gettext_lazy("Results"),
}

OVERVIEW_SECTIONS = ("governance", "management", "portfolio", "operation")


ITEMS = {
    **{
        f"{section}-overview": NavigationItem(
            f"{section}-overview",
            gettext_lazy("Overview"),
            f"management:{section}-overview",
            section,
            icon="dashboard",
        )
        for section in OVERVIEW_SECTIONS
    },
    "planning": NavigationItem(
        "planning", gettext_lazy("IT strategy"), "management:planning-list", "management", icon="target"
    ),
    "tactical-planning": NavigationItem(
        "tactical-planning",
        gettext_lazy("Tactical planning"),
        "management:planning-tactical-list",
        "management",
        icon="calendar",
    ),
    "finance": NavigationItem(
        "finance",
        gettext_lazy("Budget and finance"),
        "management:finance",
        "management",
        icon="finance",
    ),
    "service-management": NavigationItem(
        "service-management",
        gettext_lazy("Service management"),
        "management:service-management",
        "management",
        icon="trending-up",
    ),
    "releases": NavigationItem(
        "releases",
        gettext_lazy("Releases"),
        "management:release-list",
        "management",
        icon="tag",
    ),
    "index": NavigationItem("index", gettext_lazy("Management area"), "management:index"),
    "guiding_documents": NavigationItem(
        "guiding_documents",
        gettext_lazy("Guiding documents"),
        "management:guiding-document-list",
        "governance",
        icon="normative",
    ),
    "architecture": NavigationItem(
        "architecture",
        gettext_lazy("Enterprise architecture"),
        "management:architecture",
        "governance",
        icon="layers",
    ),
    "decisions": NavigationItem(
        "decisions",
        gettext_lazy("Decisions and supervision"),
        "management:decision-list",
        "governance",
        icon="decision",
    ),
    "organization": NavigationItem(
        "organization",
        gettext_lazy("Organization"),
        "management:organization",
        "governance",
        icon="organization",
    ),
    "tasks": NavigationItem(
        "tasks",
        gettext_lazy("Tasks"),
        "management:task-list",
        "management",
        icon="inbox",
        pinned=True,
    ),
    "compliance": NavigationItem(
        "compliance",
        gettext_lazy("Compliance"),
        "compliance:program-list",
        "management",
        "compliance",
        icon="check-circle",
    ),
    "risks": NavigationItem(
        "risks", gettext_lazy("Risks"), "management:risk-list", "management", icon="risk"
    ),
    "indicators": NavigationItem(
        "indicators",
        gettext_lazy("Indicators and IMR"),
        "management:indicator-list",
        "management",
        icon="indicator",
    ),
    "changes": NavigationItem(
        "changes", gettext_lazy("Changes"), "management:change-list", "management", icon="change"
    ),
    "continuity": NavigationItem(
        "continuity",
        gettext_lazy("Continuity"),
        "management:continuity-list",
        "management",
        icon="continuity",
    ),
    "supplier-performance": NavigationItem(
        "supplier-performance",
        gettext_lazy("Performance of suppliers"),
        "management:supplier-evaluation-list",
        "management",
        icon="supplier-score",
    ),
    "topology": NavigationItem(
        "topology", gettext_lazy("Topology and impact"), "management:topology", "management", icon="topology"
    ),
    "projects": NavigationItem(
        "projects", gettext_lazy("Projects"), "management:project-list", "portfolio", icon="briefcase"
    ),
    "services": NavigationItem(
        "services", gettext_lazy("Services"), "management:service-list", "portfolio", icon="services"
    ),
    "products": NavigationItem(
        "products", gettext_lazy("Products"), "management:product-list", "portfolio", icon="product"
    ),
    "applications": NavigationItem(
        "applications",
        gettext_lazy("Applications"),
        "management:application-list",
        "portfolio",
        icon="monitor",
    ),
    "configuration-items": NavigationItem(
        "configuration-items",
        gettext_lazy("Configuration Items"),
        "management:configuration-item-list",
        "portfolio",
        icon="server",
    ),
    "processes": NavigationItem(
        "processes", gettext_lazy("Processes"), "management:process-list", "portfolio", icon="processes"
    ),
    "suppliers": NavigationItem(
        "suppliers", gettext_lazy("Suppliers"), "management:supplier-list", "portfolio", icon="suppliers"
    ),
    "acquisition-items": NavigationItem(
        "acquisition-items",
        gettext_lazy("Acquisition items"),
        "management:acquisition-items",
        "portfolio",
        icon="cart",
    ),
    "acquisition-catalogs": NavigationItem(
        "acquisition-catalogs",
        gettext_lazy("Acquisition catalogs"),
        "management:acquisition-catalog-list",
        "portfolio",
        icon="list",
    ),
    "contracts": NavigationItem(
        "contracts", gettext_lazy("Contracts"), "management:contract-list", "portfolio", icon="contracts"
    ),
    "publications": NavigationItem(
        "publications",
        gettext_lazy("Publications"),
        "management:publication-list",
        "operation",
        icon="publication",
    ),
    "pages": NavigationItem(
        "pages",
        gettext_lazy("Organizational pages"),
        "management:page-list",
        "operation",
        icon="pages",
    ),
    "imports": NavigationItem(
        "imports",
        gettext_lazy("Imports"),
        "management:import-list",
        "operation",
        icon="import",
    ),
    "exports": NavigationItem(
        "exports",
        gettext_lazy("Exports and reports"),
        "management:export-list",
        "operation",
        icon="export",
    ),
    "jobs": NavigationItem(
        "jobs",
        gettext_lazy("Processing queue"),
        "management:job-list",
        "operation",
        icon="queue",
    ),
    "audit": NavigationItem(
        "audit",
        gettext_lazy("Audit trail"),
        "management:audit-list",
        "operation",
        icon="audit",
    ),
    "notifications": NavigationItem(
        "notifications", gettext_lazy("Notifications"), "management:notification-list"
    ),
    "help": NavigationItem("help", gettext_lazy("Help"), "management:help"),
    "compliance-programs": NavigationItem(
        "compliance-programs",
        gettext_lazy("Programs and baselines"),
        "compliance:program-list",
        "management",
        "compliance",
    ),
    "compliance-campaigns": NavigationItem(
        "compliance-campaigns",
        gettext_lazy("Campaigns"),
        "compliance:campaign-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-assessments": NavigationItem(
        "compliance-assessments",
        gettext_lazy("Evaluations"),
        "compliance:assessment-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-evidence": NavigationItem(
        "compliance-evidence",
        gettext_lazy("Evidence"),
        "compliance:evidence-list",
        "management",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-external-audits": NavigationItem(
        "compliance-external-audits",
        gettext_lazy("Audits and diligence"),
        "compliance:external-audit-engagement-list",
        "management",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-external-reports": NavigationItem(
        "compliance-external-reports",
        gettext_lazy("Reports received"),
        "compliance:external-report-list",
        "management",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-findings": NavigationItem(
        "compliance-findings",
        gettext_lazy("Findings and actions"),
        "compliance:finding-list",
        "management",
        "compliance",
        "compliance-results",
    ),
    "settings-overview": NavigationItem(
        "settings-overview", gettext_lazy("Overview"), "management:settings-overview", "settings"
    ),
    "settings-modules": NavigationItem(
        "settings-modules", gettext_lazy("Modules and menus"), "management:module-settings", "settings"
    ),
    "settings-users": NavigationItem(
        "settings-users", gettext_lazy("Users"), "management:user-list", "settings"
    ),
    "settings-roles": NavigationItem(
        "settings-roles", gettext_lazy("roles and permissions"), "management:access-role-list", "settings"
    ),
    "settings-units": NavigationItem(
        "settings-units", gettext_lazy("Organizational units"), "management:unit-list", "settings"
    ),
    "integrations": NavigationItem(
        "integrations", gettext_lazy("Integrations"), "management:integration-list", "settings"
    ),
    "reference-values": NavigationItem(
        "reference-values", gettext_lazy("Auxiliary lists"), "management:reference-value-list", "settings"
    ),
    "settings-flows": NavigationItem(
        "settings-flows", gettext_lazy("Configurable flows"), "management:flow-template-list", "settings"
    ),
}


def _read(*capabilities, action="read", global_only=False):
    return tuple((str(capability), action, global_only) for capability in capabilities)


_GOVERNANCE_READ = _read(*GOVERNANCE_READ_CAPABILITIES)
_CODE = CapabilityCode

# One read rule per destination: the menu entry, its page and the overview cards
# pointing at it ask the same question. A grant is (capability, action,
# global_only) and any grant opens the destination; keys without a rule are open
# to every signed-in user. Service management and releases list the readers of
# their tabs.
READ_RULES = {
    "planning": _GOVERNANCE_READ,
    "planning-cycles": _GOVERNANCE_READ,
    "planning-objectives": _GOVERNANCE_READ,
    "tactical-planning": _GOVERNANCE_READ,
    "planning-value": _read(_CODE.PLANNING_MANAGE, _CODE.PLANNING_CONTRIBUTE),
    "finance": _read(_CODE.BUDGET_MANAGE),
    "service-management": _read(
        _CODE.SERVICES_MANAGE,
        _CODE.CONFIGURATION_ITEMS_MANAGE,
        _CODE.COMPLIANCE_PROGRAMS_MANAGE,
        _CODE.PROCESSES_MANAGE,
        _CODE.CHANGES_MANAGE,
        _CODE.CHANGES_REVIEW,
        _CODE.INDICATORS_MANAGE,
        _CODE.GOVERNANCE_MANAGE,
    ),
    "releases": _read(
        "governance.releases.manage",
        "portfolio.versions.manage",
        "portfolio.technical_documents.manage",
        "operation.release_executors.manage",
    ),
    "guiding_documents": _GOVERNANCE_READ,
    "architecture": _read(_CODE.ARCHITECTURE_MANAGE, _CODE.ARCHITECTURE_REVIEW),
    "decisions": _read(_CODE.GOVERNANCE_MANAGE),
    "organization": _GOVERNANCE_READ
    + _read(_CODE.SETTINGS_UNITS_MANAGE, global_only=True)
    + _read(_CODE.SETTINGS_REFERENCE_DATA_MANAGE, action="update", global_only=True),
    "risks": _read(_CODE.GOVERNANCE_MANAGE, _CODE.COMPLIANCE_VIEW, _CODE.COMPLIANCE_ASSURANCE_READ),
    "indicators": _read(_CODE.INDICATORS_MANAGE, _CODE.INDICATORS_REVIEW),
    "changes": _read(_CODE.CHANGES_MANAGE, _CODE.CHANGES_REVIEW),
    "continuity": _read(_CODE.CONTINUITY_MANAGE, _CODE.CONTINUITY_REVIEW),
    "supplier-performance": _read(_CODE.SUPPLIER_EVALUATIONS_MANAGE, _CODE.SUPPLIER_EVALUATIONS_REVIEW),
    "topology": _read(_CODE.TOPOLOGY_MANAGE),
    "projects": _read(_CODE.PROJECTS_MANAGE, _CODE.PROGRAMS_MANAGE, _CODE.MANAGEMENT_PORTFOLIOS_MANAGE),
    "services": _read(_CODE.SERVICES_MANAGE),
    "products": _read(_CODE.PRODUCTS_MANAGE),
    "applications": _read(_CODE.APPLICATIONS_MANAGE),
    "configuration-items": _read(_CODE.CONFIGURATION_ITEMS_MANAGE),
    "processes": _read(_CODE.PROCESSES_MANAGE, _CODE.PROCESSES_REVIEW),
    "suppliers": _read(_CODE.SUPPLIERS_MANAGE, _CODE.CONTRACTS_INSPECT),
    "acquisition-items": _read(_CODE.ACQUISITION_CATALOG_READ),
    "acquisition-catalogs": _read(_CODE.ACQUISITION_CATALOG_READ),
    "contracts": _read(_CODE.CONTRACTS_MANAGE, _CODE.CONTRACTS_INSPECT),
    "contract-reviews": _read(_CODE.CONTRACTS_INSPECT, _CODE.CONTRACTS_INSPECT_REVIEW),
    "publications": _read(
        _CODE.PUBLICATIONS_PREPARE, _CODE.PUBLICATIONS_REVIEW, _CODE.PAGES_MANAGE, _CODE.AUDIT_VIEW
    ),
    "publication-sources": _read(_CODE.PUBLICATIONS_PREPARE),
    "pages": _read(_CODE.PAGES_MANAGE, _CODE.PUBLICATIONS_REVIEW, _CODE.AUDIT_VIEW, global_only=True),
    "imports": _read(_CODE.CONTRACT_IMPORT_VIEW, _CODE.CONTRACT_IMPORT_MANAGE, global_only=True)
    + _read(_CODE.SCF_CATALOG_IMPORT, action="import", global_only=True),
    "exports": _read(
        _CODE.CONTRACTS_MANAGE,
        _CODE.TASKS_MANAGE,
        _CODE.GOVERNANCE_MANAGE,
        _CODE.COMPLIANCE_VIEW,
        _CODE.COMPLIANCE_ASSURANCE_READ,
        _CODE.BUDGET_MANAGE,
        action="export",
    ),
    "settings-flows": _read(_CODE.SETTINGS_FLOWS_MANAGE, action="update", global_only=True),
    "jobs": _read(_CODE.JOBS_VIEW, global_only=True),
    "audit": _read(_CODE.AUDIT_VIEW, global_only=True),
}

# Entries that open a sibling page when their own page is unreadable.
NAVIGATION_FALLBACKS = {"exports": "compliance-reports", "products": "applications"}


def _allow_all(capability, action, global_only):
    return True


def navigation_readable(key: str, allows) -> bool:
    """Whether ``allows(capability, action, global_only)`` opens the destination ``key``."""
    rule = READ_RULES.get(key)
    return rule is None or any(allows(*grant) for grant in rule)


def user_allows(user):
    return lambda capability, action, global_only: has_action_capability(
        user, capability, action, unit_id="" if global_only else None
    )


def can_read_navigation(user, key: str) -> bool:
    return navigation_readable(key, user_allows(user))


def navigation_read_required(key: str):
    """Sign-in plus the destination's read rule, so the page answers 403 where the menu hides it."""
    if key not in READ_RULES:
        raise KeyError(key)

    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not can_read_navigation(request.user, key):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def route_read_key(namespace: str, url_name: str) -> str:
    """The READ_RULES key guarding a route: its tab when it has one, else its menu item."""
    owner = ROUTES[(namespace, url_name)]
    return owner.local_item or owner.item


def navigation_destination(key, allows, availability, *, compliance_access):
    for candidate in (key, NAVIGATION_FALLBACKS.get(key)):
        if candidate and navigation_readable(candidate, allows):
            if url := availability.destination(candidate, compliance_access=compliance_access):
                return url
    return ""


ROUTES: dict[tuple[str, str], RouteOwner] = {}

# List destinations requiring a global, local, or contextual entry.
# The information architecture test compares this registry with the HTML routes.
NAVIGABLE_LIST_DESTINATIONS = frozenset(
    {
        "management:acquisition-catalog-list",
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
        "management:architecture-list",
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
        "management:planning-tactical-list",
        "management:planning-value-list",
        "management:pool-policy-list",
        "management:process-execution-list",
        "management:process-list",
        "management:process-reference-list",
        "management:project-list",
        "management:publication-list",
        "management:publication-source-list",
        "management:reference-value-list",
        "management:risk-list",
        "management:grc-report-list",
        "management:job-position-list",
        "management:risk-policy-list",
        "management:service-list",
        "management:service-management-list",
        "management:product-list",
        "management:application-list",
        "management:configuration-item-list",
        "management:supplier-evaluation-list",
        "management:finance-appropriation-list",
        "management:finance-entry-list",
        "management:supplier-list",
        "management:task-list",
        "management:routine-list",
        "management:flow-run-list",
        "management:flow-template-list",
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


_route("management", "index", "index")
for _section in OVERVIEW_SECTIONS:
    _route("management", f"{_section}-overview", f"{_section}-overview")
for _service_route in (
    "service-management",
    "service-management-list",
    "service-management-create",
    "service-management-detail",
    "service-management-edit",
    "planning-benefit-review",
):
    _route(
        "management",
        _service_route,
        "service-management",
        None if _service_route == "service-management" else gettext_lazy("Service management"),
    )
_route("management", "unit-scope-select", "index")
_route("management", "global-search", "index")
_route("management", "flow-run-list", "tasks", gettext_lazy("Flows"))
_route("management", "flow-run-detail", "tasks", gettext_lazy("Flow"), label_source="run.subject_label")
_route("management", "flow-run-start", "tasks", gettext_lazy("Start flow"))
_route("management", "flow-run-cancel", "tasks")
for _routine_route in (
    "routine-list",
    "routine-create",
    "routine-detail",
    "routine-edit",
    "routine-schedule",
):
    _route("management", _routine_route, "tasks", gettext_lazy("Routines"))

_route("management", "task-list", "tasks")
_route("management", "task-create", "tasks", gettext_lazy("New Task"))
_route("management", "task-detail", "tasks", gettext_lazy("Task"), label_source="task.title")
_route("management", "task-edit", "tasks", gettext_lazy("Edit Task"))
_routes(
    "management",
    "tasks",
    (
        "task-transition",
        "task-bulk",
        "task-filter-save",
        "task-filter-delete",
        "task-board-move",
        "task-claim",
        "task-assign",
        "task-return",
        "task-log-time",
        "task-follow",
        "task-comment",
        "task-checklist-add",
        "task-checklist-toggle",
        "task-checklist-edit",
        "task-checklist-remove",
        "task-checklist-move",
        "task-checklist-not-applicable",
        "task-attachment-add",
        "task-attachment-download",
        "task-attachment-remove",
    ),
)
_route("management", "pool-policy-list", "tasks", gettext_lazy("Task pool policies"))
_route("management", "pool-policy-create", "tasks", gettext_lazy("New task pool policy"))
_route("management", "pool-policy-edit", "tasks", gettext_lazy("Edit task pool policy"))
_route("management", "project-list", "projects")
_route("management", "project-create", "projects", gettext_lazy("New Project"))
_route("management", "project-detail", "projects", gettext_lazy("Project"), label_source="project.code")
_route("management", "project-edit", "projects", gettext_lazy("Project settings"))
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
        "project-msproject-export",
        "project-msproject-import",
        "project-card-move",
    ),
)
_route("management", "project-task-create", "projects", gettext_lazy("New Task"))
_routes(
    "management",
    "projects",
    ("project-transition", "project-member-add", "project-member-remove"),
)
_routes(
    "management",
    "notifications",
    (
        "notification-list",
        "notification-read",
        "notification-read-all",
        "notification-open",
        "notification-settings",
    ),
)
_route("management", "notification-list", "notifications")
_route("management", "notification-read", "notifications", gettext_lazy("Notification"))
_route("management", "notification-open", "notifications", gettext_lazy("Notification"))
_route("management", "notification-settings", "notifications", gettext_lazy("Notification settings"))
_route("management", "help", "help")

_route("management", "planning-list", "planning", local_item="planning-cycles")
_routes(
    "management",
    "planning",
    (
        "planning-value-list",
        "planning-value-create",
        "planning-value-detail",
        "planning-value-edit",
        "planning-value-command",
        "planning-lot-command",
        "planning-value-refer",
        "planning-profile",
        "planning-need-disposition",
        "planning-need-defer-below",
        "planning-revision-spreadsheet",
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
        "planning-need-import",
        "planning-need-scores",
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
        "planning-plan-withdraw",
        "planning-plan-history-register",
        "planning-clone-annual",
        "planning-artifact-upload",
        "planning-artifact-withdraw",
        "planning-artifact-download",
        "planning-monitoring-detail",
        "planning-monitoring-update-create",
        "planning-monitoring-update-edit",
        "planning-monitoring-submit",
        "planning-monitoring-carry-over",
        "planning-monitoring-decide",
    ),
    local_item="planning-cycles",
)
_planning_cycle_parent = BreadcrumbSpec(
    gettext_lazy("Cycle"),
    "management:planning-cycle-detail",
    label_source="navigation_cycle.code",
    url_arg_sources=("navigation_cycle.pk",),
)
_planning_strategy_plan_parent = BreadcrumbSpec(
    gettext_lazy("Plan"),
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=plan&section=strategy",
)
_planning_approval_plan_parent = BreadcrumbSpec(
    gettext_lazy("Plan"),
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=plan&section=approvals",
)
_planning_versions_plan_parent = BreadcrumbSpec(
    gettext_lazy("Plan"),
    "management:planning-cycle-detail",
    label_source="navigation_plan.code",
    url_arg_sources=("navigation_cycle.pk",),
    url_query="?tab=versions",
)
_planning_monitoring_parent = BreadcrumbSpec(
    gettext_lazy("Period"),
    "management:planning-monitoring-detail",
    label_source="navigation_period_label",
    label_prefix=gettext_lazy("Period"),
    url_arg_sources=("navigation_period.pk",),
)
_planning_monitoring_plan_parent = BreadcrumbSpec(
    gettext_lazy("Plan"),
    "management:planning-cycle-detail",
    label_source="navigation_period.plan_revision.plan.code",
    url_arg_sources=("navigation_period.plan_revision.plan.cycle_id",),
    url_query="?tab=execution",
)
_route(
    "management",
    "planning-cycle-create",
    "planning",
    gettext_lazy("New Cycle"),
    local_item="planning-cycles",
)
_route(
    "management",
    "planning-cycle-detail",
    "planning",
    gettext_lazy("Cycle"),
    label_source="cycle.code",
    local_item="planning-cycles",
)
_route(
    "management",
    "planning-cycle-edit",
    "planning",
    gettext_lazy("Edit Cycle"),
    local_item="planning-cycles",
    context_parents=(_planning_cycle_parent,),
)
for _route_name, _label in (
    ("planning-team-member-create", gettext_lazy("New member")),
    ("planning-team-member-edit", gettext_lazy("Edit member")),
    ("planning-foundation-create", gettext_lazy("New common base")),
    ("planning-foundation-edit", gettext_lazy("Edit Common Base")),
    ("planning-campaign-edit", gettext_lazy("Needs campaign")),
    ("planning-content-create", gettext_lazy("New content")),
    ("planning-content-edit", gettext_lazy("Edit Content")),
    ("planning-need-create", gettext_lazy("New Need")),
    ("planning-need-import", gettext_lazy("Import needs")),
    ("planning-need-scores", gettext_lazy("Score needs")),
    ("planning-need-edit", gettext_lazy("Edit Need")),
    ("planning-need-alignment-create", gettext_lazy("Link need to organizational goal")),
    ("planning-need-alignment-edit", gettext_lazy("Edit Need Link to Organizational Objective")),
    ("planning-ict-alignment-create", gettext_lazy("Link IT strategic goal to organizational goal")),
    ("planning-ict-alignment-edit", gettext_lazy("Edit organizational goal alignment → IT strategic goal")),
    ("planning-foundation-decide", gettext_lazy("Common base deliberation")),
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
        gettext_lazy("New revision of the plan"),
        _planning_strategy_plan_parent,
    ),
    (
        "planning-plan-revision-edit",
        gettext_lazy("Edit plan revision"),
        _planning_strategy_plan_parent,
    ),
    ("planning-plan-decide", gettext_lazy("Deliberation of the plan"), _planning_approval_plan_parent),
    (
        "planning-plan-history-register",
        gettext_lazy("Register historical plan"),
        _planning_versions_plan_parent,
    ),
    (
        "planning-artifact-upload",
        gettext_lazy("Attach signed plan"),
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
    gettext_lazy("Monitoring period"),
    label_source="navigation_period_label",
    local_item="planning-cycles",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Cycle"),
            "management:planning-cycle-detail",
            label_source="period.plan_revision.plan.cycle.code",
            url_arg_sources=("period.plan_revision.plan.cycle_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Plan"),
            "management:planning-cycle-detail",
            label_source="period.plan_revision.plan.code",
            url_arg_sources=("period.plan_revision.plan.cycle_id",),
            url_query="?tab=execution",
        ),
    ),
)
for _route_name, _label in (
    ("planning-monitoring-update-create", gettext_lazy("New Update")),
    ("planning-monitoring-update-edit", gettext_lazy("Edit update")),
    ("planning-monitoring-decide", gettext_lazy("Monitoring decision")),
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
    gettext_lazy("Strategic IT objectives"),
    local_item="planning-objectives",
)
_route(
    "management",
    "objective-detail",
    "planning",
    gettext_lazy("Strategic ICT Goal"),
    label_source="objective.title",
    parents=((gettext_lazy("Strategic IT objectives"), "management:objective-list"),),
    local_item="planning-objectives",
)
_route("management", "decision-list", "decisions")
_route("management", "decision-create", "decisions", gettext_lazy("New decision"))
_route("management", "decision-detail", "decisions", gettext_lazy("Decision"), label_source="decision.title")
_route("management", "decision-edit", "decisions", gettext_lazy("Edit decision"))
_route("management", "decision-implement", "decisions", gettext_lazy("Mark implemented"))
_route("management", "decision-cancel", "decisions", gettext_lazy("Cancel decision"))
_route("management", "organization", "organization")
_route("management", "governance-profile-edit", "organization", gettext_lazy("Edit Organization Profile"))
_route("management", "governance-body-create", "organization", gettext_lazy("New governance instance"))
_route("management", "governance-body-edit", "organization", gettext_lazy("Edit Governance instance"))
_route("management", "guiding-document-list", "guiding_documents")
_route("management", "control-search", "guiding_documents")
_route("management", "guiding-document-create", "guiding_documents", gettext_lazy("New guiding document"))
_route(
    "management",
    "guiding-document-detail",
    "guiding_documents",
    gettext_lazy("Reference document"),
    label_source="item.code",
)
_route("management", "guiding-document-edit", "guiding_documents", gettext_lazy("Edit Document"))
_route("management", "guiding-document-revision-create", "guiding_documents", gettext_lazy("New revision"))
_route("management", "guiding-document-revision-edit", "guiding_documents", gettext_lazy("Edit revision"))
_route(
    "management",
    "institutional-objective-create",
    "guiding_documents",
    gettext_lazy("New Strategic Organizational Goal"),
)
_route(
    "management",
    "institutional-objective-edit",
    "guiding_documents",
    gettext_lazy("Edit Organizational Strategic Goal"),
)
_route(
    "management",
    "institutional-objective-delete",
    "guiding_documents",
    gettext_lazy("Delete Organizational Strategic Goal"),
)
_route(
    "management",
    "institutional-theme-create",
    "guiding_documents",
    gettext_lazy("New organizational strategic theme"),
)
_route(
    "management",
    "institutional-theme-edit",
    "guiding_documents",
    gettext_lazy("Edit organizational strategic theme"),
)
_route(
    "management",
    "institutional-theme-delete",
    "guiding_documents",
    gettext_lazy("Delete organizational strategic theme"),
)
_route(
    "management",
    "institutional-target-create",
    "guiding_documents",
    gettext_lazy("New annual organizational indicator target"),
)
_route(
    "management",
    "institutional-target-edit",
    "guiding_documents",
    gettext_lazy("Edit annual organizational indicator target"),
)
_route(
    "management",
    "institutional-target-delete",
    "guiding_documents",
    gettext_lazy("Delete annual organizational indicator target"),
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
_route("management", "risk-create", "risks", gettext_lazy("New risk"))
_route("management", "risk-detail", "risks", gettext_lazy("Risk"), label_source="risk.title")
_route("management", "risk-edit", "risks", gettext_lazy("Edit Risk"))
_route("management", "risk-policy-list", "risks", gettext_lazy("Risk policies"))
_route("management", "risk-policy-create", "risks", gettext_lazy("New policy"))
_route("management", "risk-policy-edit", "risks", gettext_lazy("Edit Policy"))
_route("management", "risk-policy-approve", "risks", gettext_lazy("Approve policy"))
_route("management", "indicator-list", "indicators")
_route("management", "indicator-create", "indicators", gettext_lazy("New indicator"))
_route(
    "management", "indicator-detail", "indicators", gettext_lazy("Indicator"), label_source="indicator.name"
)
_indicator_parent = BreadcrumbSpec(
    gettext_lazy("Indicator"),
    "management:indicator-detail",
    label_source="indicator.name",
    url_arg_sources=("indicator.pk",),
)
_route(
    "management",
    "indicator-edit",
    "indicators",
    gettext_lazy("Edit indicator"),
    context_parents=(_indicator_parent,),
)
_route(
    "management",
    "measurement-create",
    "indicators",
    gettext_lazy("New measurement"),
    context_parents=(_indicator_parent,),
)
_route(
    "management",
    "measurement-edit",
    "indicators",
    gettext_lazy("Measurement"),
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
_route("management", "change-create", "changes", gettext_lazy("New Change Assessment"))
_route("management", "change-detail", "changes", gettext_lazy("Change"), label_source="change.title")
_route("management", "change-edit", "changes", gettext_lazy("Edit Change"))
_routes(
    "management",
    "changes",
    ("change-assess", "change-return", "change-decide", "change-reassign", "change-close"),
)
_route("management", "continuity-list", "continuity")
_route("management", "continuity-create", "continuity", gettext_lazy("New plan"))
_route("management", "continuity-detail", "continuity", gettext_lazy("Plan"), label_source="plan.title")
_continuity_parent = BreadcrumbSpec(
    gettext_lazy("Plan"),
    "management:continuity-detail",
    label_source="plan.title",
    url_arg_sources=("plan.pk",),
)
_route(
    "management",
    "continuity-edit",
    "continuity",
    gettext_lazy("Edit plan"),
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-create",
    "continuity",
    gettext_lazy("New exercise"),
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-edit",
    "continuity",
    gettext_lazy("Exercise"),
    label_source="navigation_exercise_label",
    context_parents=(_continuity_parent,),
)
_route(
    "management",
    "continuity-exercise-complete",
    "continuity",
    gettext_lazy("Exercise"),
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
_route("management", "finance", "finance")
_route("management", "finance-appropriation-list", "finance", gettext_lazy("Appropriations"))
_route("management", "finance-appropriation-create", "finance", gettext_lazy("New appropriation"))
_route("management", "finance-appropriation-edit", "finance", gettext_lazy("Edit appropriation"))
_route(
    "management",
    "finance-appropriation-detail",
    "finance",
    gettext_lazy("Appropriation"),
    label_source="appropriation.code",
)
_route("management", "finance-movement-create", "finance", gettext_lazy("New budget movement"))
_route("management", "finance-entry-list", "finance", gettext_lazy("Financial entries"))
_route("management", "finance-entry-create", "finance", gettext_lazy("New expense without a contract"))
_route("management", "finance-entry-edit", "finance", gettext_lazy("Edit expense without a contract"))
_route("management", "finance-import", "finance", gettext_lazy("Import financial entries"))
_route("management", "finance-accrual", "finance", gettext_lazy("Projected accrual budget"))
_route("management", "finance-cash", "finance", gettext_lazy("Projected cash flow"))
_route("management", "finance-carryover", "finance", gettext_lazy("Carried-over commitments"))
_route("management", "finance-forecast-create", "finance", gettext_lazy("New forecast"))
_route("management", "finance-forecast-edit", "finance", gettext_lazy("Edit forecast"))
_routes(
    "management",
    "finance",
    (
        "finance-forecast-delete",
        "finance-export-projection",
        "finance-export-appropriations",
    ),
)
_route("management", "supplier-evaluation-list", "supplier-performance")
_route(
    "management",
    "supplier-evaluation-create",
    "supplier-performance",
    gettext_lazy("New evaluation"),
)
_route(
    "management",
    "supplier-evaluation-edit",
    "supplier-performance",
    gettext_lazy("Edit Evaluation"),
)
_route(
    "management",
    "supplier-evaluation-detail",
    "supplier-performance",
    gettext_lazy("Evaluation"),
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
_route("management", "architecture-graph", "architecture")
_route("management", "planning-handover", "planning", local_item="planning-cycles")
_route("management", "planning-tactical-create", "planning", local_item="planning-cycles")
for _bpm_route in (
    "bpm-workspace",
    "bpm-start",
    "bpm-launch",
    "bpm-element-link",
    "bpm-cycle",
    "bpm-edit",
    "bpm-referral",
    "bpm-model",
    "bpm-model-data",
):
    _route("management", _bpm_route, "processes", gettext_lazy("Process improvement"))

for _architecture_route in (
    "architecture",
    "architecture-list",
    "architecture-create",
    "architecture-edit",
    "architecture-detail",
    "architecture-command",
    "architecture-capture",
    "architecture-import",
    "architecture-export",
    "architecture-matrices",
):
    _route("management", _architecture_route, "architecture")
for _assurance_route in (
    "planning-assurance",
    "planning-assessment-create",
    "planning-assessment-edit",
    "planning-assessment-consolidate",
    "planning-solution-select",
    "planning-authority",
    "planning-allocation-create",
    "planning-allocation-edit",
    "planning-allocation-delete",
):
    _route("management", _assurance_route, "planning", local_item="planning-cycles")
_route("management", "topology-inventory-list", "topology", gettext_lazy("Topology Inventory"))
_route("management", "topology-matrix", "topology", gettext_lazy("Consumer × dependency matrix"))
_route("management", "topology-matrix-export", "topology", gettext_lazy("Export matrix"))
_route("management", "topology-graph", "topology")
_route("management", "topology-node-scope", "topology", gettext_lazy("Set Unit"), label_source="title")
_route("management", "edge-create", "topology", gettext_lazy("New Relationship"), label_source="title")
_route("management", "edge-edit", "topology", gettext_lazy("Edit Relationship"), label_source="title")
_route("management", "edge-delete", "topology", gettext_lazy("Remove relation"), label_source="title")

for _reference_route in ("list", "detail", "adopt", "diagram", "snapshot"):
    _route(
        "management", f"process-reference-{_reference_route}", "processes", gettext_lazy("Platform workflows")
    )

_route("management", "process-monitoring", "processes", gettext_lazy("Execution monitoring"))
for _monitoring_route in (
    "process-monitoring-detail",
    "process-monitoring-indicator-source",
    "process-monitoring-measurement-prepare",
    "process-execution-list",
):
    _route(
        "management",
        _monitoring_route,
        "processes",
        gettext_lazy("Execution monitoring"),
        label_source="entry.name",
    )
for _execution_route in ("process-execution-detail", "process-execution-event-correct"):
    _route(
        "management",
        _execution_route,
        "processes",
        gettext_lazy("Execution"),
        label_source="execution.subject_label",
    )

for _item, _route_prefix, _singular, _source in (
    ("services", "service", gettext_lazy("Service"), "service.name"),
    ("products", "product", gettext_lazy("Product"), "record.name"),
    ("applications", "application", gettext_lazy("Application"), "record.name"),
    ("configuration-items", "configuration-item", gettext_lazy("Configuration Item"), "record.name"),
    ("processes", "process", gettext_lazy("Process"), "process.name"),
    ("suppliers", "supplier", gettext_lazy("Supplier"), "supplier.legal_name"),
    ("contracts", "contract", gettext_lazy("Contract"), "contract.display_number"),
):
    _route("management", f"{_route_prefix}-list", _item)
    _route(
        "management",
        f"{_route_prefix}-create",
        _item,
        format_lazy(gettext_lazy("New {value0}"), value0=f"{_singular.lower()}"),
        label_source="title",
    )
    _route("management", f"{_route_prefix}-detail", _item, _singular, label_source=_source)
    _route(
        "management",
        f"{_route_prefix}-edit",
        _item,
        format_lazy(gettext_lazy("Edit {value0}"), value0=f"{_singular.lower()}"),
        label_source="title",
    )

for _item, _route_prefix in (
    ("services", "service"),
    ("products", "product"),
    ("applications", "application"),
    ("configuration-items", "configuration-item"),
):
    _route("management", f"{_route_prefix}-lifecycle", _item)

_contract_parent = BreadcrumbSpec(
    gettext_lazy("Contract"),
    "management:contract-detail",
    label_source="contract.display_number",
    url_arg_sources=("contract.pk",),
)
_route(
    "management",
    "contract-edit",
    "contracts",
    gettext_lazy("Edit Contract"),
    context_parents=(_contract_parent,),
)
_route(
    "management",
    "contract-close",
    "contracts",
    gettext_lazy("Close contract"),
    context_parents=(_contract_parent,),
)
_route(
    "management",
    "contract-reopen",
    "contracts",
    gettext_lazy("Reopen contract"),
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
        "contract-review-delete",
        "export-create",
    ),
)
for _route_name, _label in (
    ("instrument-create", gettext_lazy("Add instrument")),
    ("assignment-create", gettext_lazy("Add responsible")),
    ("financial-create", gettext_lazy("Add financial entry")),
    ("obligation-create", gettext_lazy("Add obligation")),
    ("instrument-edit", gettext_lazy("Edit instrument")),
    ("assignment-edit", gettext_lazy("Edit responsible")),
    ("financial-edit", gettext_lazy("Edit financial entry")),
    ("obligation-edit", gettext_lazy("Updating compliance with obligation")),
    ("contract-review-create", gettext_lazy("New monitoring record")),
    ("contract-review-edit", gettext_lazy("Edit monitoring record")),
    ("export-create", gettext_lazy("Export contracts")),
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
    gettext_lazy("Contract execution monitoring"),
    local_item="contract-reviews",
)
_route(
    "management",
    "contract-review-edit",
    "contracts",
    gettext_lazy("Monitoring record"),
    label_source="navigation_review_label",
    local_item="contract-reviews",
    context_parents=(_contract_parent,),
)
for _route_name in (
    "contract-review-submit",
    "contract-review-return",
    "contract-review-approve",
    "contract-review-reassign",
    "contract-review-delete",
):
    _route("management", _route_name, "contracts", local_item="contract-reviews")
_route("management", "export-list", "exports", gettext_lazy("Exports"))
_route(
    "management",
    "export-detail",
    "exports",
    gettext_lazy("Export"),
    parents=((gettext_lazy("Exports"), "management:export-list"),),
)
_route("management", "export-download", "exports")

_route("management", "publication-list", "publications")
_route(
    "management",
    "publication-source-list",
    "publications",
    gettext_lazy("Prepare content"),
    local_item="publication-sources",
)
_route("management", "publication-prepare", "publications", gettext_lazy("Prepare publication"))
_route(
    "management",
    "publication-detail",
    "publications",
    gettext_lazy("Publication"),
    label_source="publication.title",
)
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
_route("management", "page-create", "pages", gettext_lazy("New Page"))
_route("management", "page-edit", "pages", gettext_lazy("Edit Page"))
_route("management", "import-list", "imports")
_route("management", "import-upload", "imports", gettext_lazy("New import"), label_source="title")
_route("management", "import-template", "imports")
_route("management", "import-detail", "imports", gettext_lazy("Import"), label_source="batch.original_name")
_route("management", "import-confirm", "imports")
_route("management", "scf-import-upload", "imports", gettext_lazy("Import SCF Catalog"), label_source="title")
_route(
    "management",
    "scf-import-detail",
    "imports",
    gettext_lazy("SCF catalog import"),
    label_source="batch.original_name",
)
_route("management", "scf-import-confirm", "imports")
_route("management", "job-list", "jobs")
_route("management", "job-detail", "jobs", gettext_lazy("Job detail"))
_route("management", "job-retry", "jobs")
_route("management", "settings-overview", "settings-overview")
_route("management", "module-settings", "settings-modules")
_route("management", "user-list", "settings-users")
_route(
    "management", "user-detail", "settings-users", gettext_lazy("User"), label_source="managed_user.username"
)
_route("management", "responsible-create", "settings-users", gettext_lazy("New user"))
_route("management", "responsible-edit", "settings-users", gettext_lazy("Edit User"))
_route("management", "access-role-list", "settings-roles")
_route("management", "access-role-create", "settings-roles", gettext_lazy("New role"))
_route(
    "management",
    "access-role-detail",
    "settings-roles",
    gettext_lazy("Role"),
    label_source="access_role.name",
)
_route("management", "access-role-edit", "settings-roles", gettext_lazy("Edit role"))
_route("management", "access-role-clone", "settings-roles", gettext_lazy("Clone role"))
_route("management", "access-role-deactivate", "settings-roles")
_route("management", "segregation-rule-list", "settings-roles", gettext_lazy("Segregation matrix"))
_route("management", "segregation-rule-create", "settings-roles", gettext_lazy("New incompatibility"))
_route("management", "segregation-rule-edit", "settings-roles", gettext_lazy("Edit incompatibility"))
_route("management", "segregation-rule-delete", "settings-roles")
_route("management", "role-assignment-create", "settings-users", gettext_lazy("New role assignment"))
_route("management", "role-assignment-edit", "settings-users", gettext_lazy("Edit role Assignment"))
_route("management", "role-assignment-delete", "settings-users")
_route("management", "unit-list", "settings-units")
_route("management", "reference-data", "settings-units")
_route("management", "unit-create", "settings-units", gettext_lazy("New Unit"))
_route("management", "unit-edit", "settings-units", gettext_lazy("Edit unit"))
_route("management", "unit-positions", "settings-units", gettext_lazy("Positions"))
_route("management", "position-create", "settings-units", gettext_lazy("New position"))
_route("management", "position-edit", "settings-units", gettext_lazy("Edit position"))
_routes("management", "settings-units", ("position-vacate", "position-delete"))
_route("management", "job-position-list", "settings-units", gettext_lazy("Career positions and functions"))
_route("management", "job-position-create", "settings-units", gettext_lazy("New career position or function"))
_route("management", "job-position-edit", "settings-units", gettext_lazy("Edit career position or function"))
_route("management", "integration-list", "integrations")
_route("management", "integration-create", "integrations", gettext_lazy("New integration"))
_route("management", "integration-edit", "integrations", gettext_lazy("Edit Integration"))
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
_route("management", "flow-template-list", "settings-flows")
_route("management", "flow-template-create", "settings-flows", gettext_lazy("New flow template"))
_route(
    "management",
    "flow-template-detail",
    "settings-flows",
    gettext_lazy("Flow template"),
    label_source="template.name",
)
_route("management", "flow-template-edit", "settings-flows", gettext_lazy("Edit flow template"))
_route("management", "flow-template-duplicate", "settings-flows")
_route("management", "flow-calendar", "settings-flows", gettext_lazy("Institutional calendar"))
_route("management", "reference-value-list", "reference-values")
for _route_name, _label in (
    ("reference-value-create", gettext_lazy("New selection value")),
    ("reference-value-edit", gettext_lazy("Edit Selection Value")),
):
    _route("management", _route_name, "reference-values", _label)
_route("management", "audit-list", "audit")
_route(
    "management",
    "audit-detail",
    "audit",
    gettext_lazy("Audit event"),
    parents=((gettext_lazy("Audit trail"), "management:audit-list"),),
)

_route("compliance", "catalog-list", "guiding_documents", gettext_lazy("SCF catalog"))
_route(
    "compliance",
    "catalog-detail",
    "guiding_documents",
    gettext_lazy("SCF catalog"),
    label_source="release.version",
    label_prefix="SCF ",
    parents=((gettext_lazy("SCF catalog"), "compliance:catalog-list"),),
)
_route(
    "compliance",
    "control-detail",
    "guiding_documents",
    gettext_lazy("SCF Control"),
    label_source="control.code",
    parents=((gettext_lazy("SCF catalog"), "compliance:catalog-list"),),
)

_route("compliance", "effective-control-list", "compliance-programs", gettext_lazy("Effective controls"))
_route("compliance", "tracking-list", "compliance-findings", gettext_lazy("Compliance pending items"))
_route("compliance", "program-list", "compliance-programs")
_route("compliance", "program-create", "compliance-programs", gettext_lazy("New Program"))
_route(
    "compliance",
    "program-detail",
    "compliance-programs",
    gettext_lazy("Program"),
    label_source="program.code",
)
_route("compliance", "program-edit", "compliance-programs", gettext_lazy("Edit Program"))
_route("compliance", "program-archive", "compliance-programs")
_program_parent = BreadcrumbSpec(
    gettext_lazy("Program"),
    "compliance:program-detail",
    label_source="program.code",
    url_arg_sources=("program.pk",),
)
_route(
    "compliance",
    "program-edit",
    "compliance-programs",
    gettext_lazy("Edit Program"),
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "baseline-create",
    "compliance-programs",
    gettext_lazy("New revision"),
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "baseline-detail",
    "compliance-programs",
    gettext_lazy("Baseline"),
    label_source="baseline.revision",
    label_prefix=gettext_lazy("Baseline r"),
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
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
        "baseline-schedule",
        "control-responsibility-add",
        "control-responsibility-remove",
        "exception-decide",
        "exception-revoke",
    ),
)
_route(
    "compliance",
    "program-control-edit",
    "compliance-programs",
    gettext_lazy("Configure Control"),
    label_source="title",
)
_route(
    "compliance", "control-test-create", "compliance-programs", gettext_lazy("New test"), label_source="title"
)
_route(
    "compliance",
    "exception-create",
    "compliance-programs",
    gettext_lazy("New exception"),
    label_source="title",
)

_route("compliance", "campaign-list", "compliance-campaigns")
_route(
    "compliance",
    "campaign-create",
    "compliance-campaigns",
    gettext_lazy("New campaign"),
    context_parents=(_program_parent,),
)
_route("compliance", "program-control-search", "compliance-campaigns")
_route(
    "compliance",
    "campaign-detail",
    "compliance-campaigns",
    gettext_lazy("Campaign"),
    label_source="campaign.name",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="campaign.program.code",
            url_arg_sources=("campaign.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Baseline"),
            "compliance:baseline-detail",
            label_source="campaign.baseline.revision",
            label_prefix=gettext_lazy("Baseline r"),
            url_arg_sources=("campaign.baseline_id",),
        ),
    ),
)
_route("compliance", "campaign-cancel", "compliance-campaigns")
_route("compliance", "campaign-close", "compliance-campaigns")
_route("compliance", "assessment-remove", "compliance-campaigns")
_route("compliance", "assessment-list", "compliance-assessments")
_route(
    "compliance",
    "assessment-detail",
    "compliance-assessments",
    gettext_lazy("Evaluation"),
    label_source="assessment.program_control.control.code",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="assessment.campaign.program.code",
            url_arg_sources=("assessment.campaign.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Baseline"),
            "compliance:baseline-detail",
            label_source="assessment.campaign.baseline.revision",
            label_prefix=gettext_lazy("Baseline r"),
            url_arg_sources=("assessment.campaign.baseline_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Campaign"),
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
    gettext_lazy("Execute evaluation"),
    label_source="assessment.program_control.control.code",
    label_prefix=gettext_lazy("Run"),
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="assessment.campaign.program.code",
            url_arg_sources=("assessment.campaign.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Baseline"),
            "compliance:baseline-detail",
            label_source="assessment.campaign.baseline.revision",
            label_prefix=gettext_lazy("Baseline r"),
            url_arg_sources=("assessment.campaign.baseline_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Campaign"),
            "compliance:campaign-detail",
            label_source="assessment.campaign.name",
            url_arg_sources=("assessment.campaign_id",),
        ),
    ),
)
_routes(
    "compliance",
    "compliance-assessments",
    ("assessment-add-test", "assessment-submit", "assessment-review", "assessment-withdraw"),
)
_route("compliance", "evidence-list", "compliance-evidence")
_routes(
    "compliance",
    "compliance-evidence",
    ("evidence-upload", "evidence-reuse", "evidence-download", "evidence-remove"),
)

_route("compliance", "external-audit-engagement-list", "compliance-external-audits")
_route(
    "compliance",
    "external-audit-engagement-create",
    "compliance-external-audits",
    gettext_lazy("New external audit"),
    label_source="title",
    context_parents=(_program_parent,),
)
_route(
    "compliance",
    "external-audit-engagement-detail",
    "compliance-external-audits",
    gettext_lazy("External audit"),
    label_source="engagement.reference",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="engagement.program.code",
            url_arg_sources=("engagement.program_id",),
        ),
    ),
)
_route("compliance", "external-audit-engagement-close", "compliance-external-audits")
_external_audit_parent = BreadcrumbSpec(
    gettext_lazy("Audit"),
    "compliance:external-audit-engagement-detail",
    label_source="engagement.reference",
    url_arg_sources=("engagement.pk",),
)
_external_audit_program_parent = BreadcrumbSpec(
    gettext_lazy("Program"),
    "compliance:program-detail",
    label_source="engagement.program.code",
    url_arg_sources=("engagement.program_id",),
)
_route(
    "compliance",
    "external-audit-diligence-create",
    "compliance-external-audits",
    gettext_lazy("New diligence"),
    label_source="title",
    context_parents=(_external_audit_program_parent, _external_audit_parent),
)
_route(
    "compliance",
    "external-audit-diligence-detail",
    "compliance-external-audits",
    gettext_lazy("Diligence"),
    label_source="diligence.reference",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="diligence.engagement.program.code",
            url_arg_sources=("diligence.engagement.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Audit"),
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
    gettext_lazy("Request extension"),
    label_source="title",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="diligence.engagement.program.code",
            url_arg_sources=("diligence.engagement.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Audit"),
            "compliance:external-audit-engagement-detail",
            label_source="diligence.engagement.reference",
            url_arg_sources=("diligence.engagement_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Diligence"),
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
    gettext_lazy("New report received"),
    label_source="title",
    context_parents=(_external_audit_program_parent, _external_audit_parent),
)
_route(
    "compliance",
    "external-report-detail",
    "compliance-external-reports",
    gettext_lazy("Report received"),
    label_source="report.reference",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="report.program.code",
            url_arg_sources=("report.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Audit"),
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
    gettext_lazy("New finding"),
    label_source="title",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="report.program.code",
            url_arg_sources=("report.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Audit"),
            "compliance:external-audit-engagement-detail",
            label_source="report.engagement.reference",
            url_arg_sources=("report.engagement_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Report"),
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
    gettext_lazy("Finding"),
    label_source="finding.title",
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="finding.program.code",
            url_arg_sources=("finding.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Audit"),
            "compliance:external-audit-engagement-detail",
            label_source="finding.external_report.engagement.reference",
            url_arg_sources=("finding.external_report.engagement_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Report"),
            "compliance:external-report-detail",
            label_source="finding.external_report.reference",
            url_arg_sources=("finding.external_report_id",),
        ),
    ),
)
_finding_parent = BreadcrumbSpec(
    gettext_lazy("Finding"),
    "compliance:finding-detail",
    label_source="finding.title",
    url_arg_sources=("finding.pk",),
)
_route(
    "compliance",
    "finding-reassess",
    "compliance-campaigns",
    gettext_lazy("Reevaluate control"),
    context_parents=(_program_parent, _finding_parent),
)
_finding_program_parent = BreadcrumbSpec(
    gettext_lazy("Program"),
    "compliance:program-detail",
    label_source="finding.program.code",
    url_arg_sources=("finding.program_id",),
)
_finding_audit_parent = BreadcrumbSpec(
    gettext_lazy("Audit"),
    "compliance:external-audit-engagement-detail",
    label_source="finding.external_report.engagement.reference",
    url_arg_sources=("finding.external_report.engagement_id",),
)
_finding_report_parent = BreadcrumbSpec(
    gettext_lazy("Report"),
    "compliance:external-report-detail",
    label_source="finding.external_report.reference",
    url_arg_sources=("finding.external_report_id",),
)
_route(
    "compliance",
    "finding-edit",
    "compliance-findings",
    gettext_lazy("Edit finding"),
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
    gettext_lazy("New action"),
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
    "finding-action-edit",
    "compliance-findings",
    gettext_lazy("Edit action"),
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
    gettext_lazy("Request extension"),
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
        "finding-link-controls",
        "finding-action-move",
        "finding-action-cancel",
        "finding-action-evidence-upload",
        "finding-action-evidence-remove",
        "finding-response-submit",
        "finding-response-send",
        "finding-response-review",
        "finding-deadline-extension-decide",
    ),
)
_route("compliance", "report-list", "exports", gettext_lazy("Compliance"), local_item="compliance-reports")
_route(
    "compliance",
    "report-request",
    "exports",
    gettext_lazy("New export"),
    label_source="title",
    local_item="compliance-reports",
    parents=((gettext_lazy("Compliance"), "compliance:report-list"),),
    context_parents=(_program_parent,),
)
_route("compliance", "report-download", "exports", local_item="compliance-reports")


PINNED_ITEMS = tuple(item for item in ITEMS.values() if item.pinned)


def _sidebar_link(item, state, *, allows, compliance_access, availability):
    if not item.icon or item.key == "applications":
        return None
    if item.area == "compliance" and not compliance_access:
        return None
    url = navigation_destination(item.key, allows, availability, compliance_access=compliance_access)
    if not url:
        return None
    return {
        "key": item.key,
        "label": item.label,
        "url": url,
        "icon": item.icon,
        "active": state["item"] == item.key or bool(item.area and state["area"] == item.area),
    }


def pinned_navigation(state, *, compliance_access, availability=None):
    from core.module_access import ModuleAvailability

    availability = availability or ModuleAvailability()
    links = []
    for item in PINNED_ITEMS:
        link = _sidebar_link(
            item,
            state,
            allows=_allow_all,
            compliance_access=compliance_access,
            availability=availability,
        )
        if link:
            links.append(link)
    return links


def sidebar_navigation(state, *, compliance_access, allows=_allow_all, availability=None):
    from core.module_access import ModuleAvailability

    availability = availability or ModuleAvailability()
    sections = []
    for section, label in SECTIONS.items():
        links = []
        for item in ITEMS.values():
            if item.pinned or item.section != section:
                continue
            link = _sidebar_link(
                item,
                state,
                allows=allows,
                compliance_access=compliance_access,
                availability=availability,
            )
            if link:
                links.append(link)
        # A section offering only its overview has nothing the user can read.
        if all(link["key"] == f"{section}-overview" for link in links):
            continue
        sections.append(
            {
                "key": section,
                "label": label,
                "icon": SECTION_ICONS.get(section, ""),
                "items": links,
                "active": state["section"] == section
                and state["item"] not in {item.key for item in PINNED_ITEMS},
            }
        )
    return sections


def command_palette_destinations(sections, *, show_settings: bool, pinned=()) -> list[dict[str, str]]:
    """Flatten the permitted sidebar navigation into quick-navigation entries."""
    destinations = []
    for item in pinned:
        destinations.append({"label": str(item["label"]), "url": item["url"], "section": ""})
    for section in sections:
        for item in section["items"]:
            destinations.append(
                {
                    "label": str(item["label"]),
                    "url": item["url"],
                    "section": str(section["label"]),
                }
            )
    if show_settings:
        destinations.append(
            {
                "label": str(SECTIONS["settings"]),
                "url": reverse("management:settings-overview"),
                "section": "",
            }
        )
    for key in ("notifications", "help"):
        item = ITEMS[key]
        destinations.append({"label": str(item.label), "url": reverse(item.url_name), "section": ""})
    return destinations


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
    "compliance-reports": NavigationItem(
        "compliance-reports", gettext_lazy("Compliance"), "compliance:report-list"
    ),
    "planning-objectives": NavigationItem(
        "planning-objectives", gettext_lazy("Strategic IT objectives"), "management:objective-list"
    ),
    "planning-value": NavigationItem(
        "planning-value", gettext_lazy("Demands and value"), "management:planning-value-list"
    ),
    "contract-reviews": NavigationItem(
        "contract-reviews", gettext_lazy("Contract execution monitoring"), "management:contract-review-list"
    ),
    "publication-sources": NavigationItem(
        "publication-sources", gettext_lazy("Prepare content"), "management:publication-source-list"
    ),
}


def _local_link(
    key: str,
    *,
    active: bool,
    item_key: str | None = None,
    label: str | None = None,
    mobile_current: bool | None = None,
    url_args: tuple = (),
) -> dict[str, object]:
    item_key = item_key or key
    item = ITEMS[item_key] if item_key in ITEMS else LOCAL_ITEMS[item_key]
    return {
        "key": key,
        "label": label or item.label,
        "url": reverse(item.url_name, args=url_args),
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
            _local_link("exports", label=gettext("Exports"), active=local_item == "exports"),
        ]
        if compliance_access:
            primary.append(_local_link("compliance-reports", active=local_item == "compliance-reports"))
        return {"label": ITEMS[item].label, "primary": primary if len(primary) > 1 else [], "secondary": []}

    if item == "planning":
        return {
            "label": gettext("Planning"),
            "primary": [
                _local_link(
                    "planning-cycles",
                    item_key="planning",
                    label=gettext("Cycles and plans"),
                    active=local_item != "planning-objectives",
                ),
                _local_link("planning-objectives", active=local_item == "planning-objectives"),
            ],
            "secondary": [],
        }

    if item == "tactical-planning":
        return {
            "label": gettext("Tactical planning"),
            "primary": [
                _local_link(
                    "tactical-planning",
                    label=gettext("Cycles and plans"),
                    active=local_item != "planning-value",
                ),
                _local_link("planning-value", active=local_item == "planning-value", url_args=("needs",)),
            ],
            "secondary": [],
        }

    if area == "compliance":
        local_labels = {
            "compliance-external-audits": gettext("Audits"),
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
                label=gettext("Programs"),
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

    if item in {"products", "applications", "configuration-items"}:
        return {
            "label": SECTIONS["portfolio"],
            "primary": [
                _local_link(key, active=item == key)
                for key in ("products", "applications", "configuration-items")
            ],
            "secondary": [],
        }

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


def _architecture_navigation(request, match, breadcrumbs):
    from core.permissions import has_action_capability
    from governance.services.architecture import RESOURCES

    route = match.url_name
    kind = match.kwargs.get("kind", "snapshots" if route == "architecture-capture" else "elements")
    resource = RESOURCES.get(kind)
    if resource is None:
        return breadcrumbs, {}
    can_read = has_action_capability(request.user, CapabilityCode.ARCHITECTURE_MANAGE, "read")
    current = "matrices" if route == "architecture-matrices" else kind
    links = [
        {
            "key": f"architecture-{key}",
            "label": definition[1],
            "url": reverse("management:architecture-list", args=[key]),
            "active": current == key,
            "mobile_current": current == key,
        }
        for key, definition in RESOURCES.items()
    ]
    links.append(
        {
            "key": "architecture-matrices",
            "label": gettext("Coverage and dependencies"),
            "url": reverse("management:architecture-matrices"),
            "active": current == "matrices",
            "mobile_current": current == "matrices",
        }
    )
    navigation = {"label": ITEMS["architecture"].label, "primary": links if can_read else [], "secondary": []}
    crumbs = breadcrumbs[:-1] + [
        {"label": ITEMS["architecture"].label, "url": reverse("management:architecture")}
    ]
    if route == "architecture-matrices":
        return crumbs + [{"label": gettext("Coverage and dependencies"), "current": True}], navigation
    resource_crumb = {"label": resource[1]}
    if route in {"architecture", "architecture-list"}:
        resource_crumb["current"] = True
        return crumbs + [resource_crumb], navigation
    resource_crumb["url"] = reverse("management:architecture-list", args=[kind])
    crumbs.append(resource_crumb)
    if match.kwargs.get("pk"):
        record = {"label": gettext("Record"), "label_source": "item.title"}
        if route == "architecture-detail":
            record["current"] = True
            return crumbs + [record], navigation
        record["url"] = reverse("management:architecture-detail", args=[kind, match.kwargs["pk"]])
        crumbs.append(record)
    labels = {
        "architecture-create": gettext("New record"),
        "architecture-edit": gettext("Edit"),
        "architecture-import": gettext("Import architecture"),
        "architecture-capture": gettext("Capture verified baseline"),
    }
    operations = {
        "verify": gettext("Verify realized architecture"),
        "retire": gettext("Retire"),
        "realize": gettext("Confirm transition acceptance"),
    }
    label = labels.get(
        route, operations.get(match.kwargs.get("operation"), gettext("Record architecture evidence"))
    )
    return crumbs + [{"label": label, "current": True}], navigation


LIST_QUERY_SESSION_KEY = "list_queries"
LIST_QUERY_MAX_LENGTH = 1000
LIST_QUERY_MAX_ROUTES = 40


def _remember_list_query(request, url_name: str) -> None:
    """Keep the filters of the list just shown, so breadcrumbs lead back to the same view."""
    session = getattr(request, "session", None)
    if session is None or request.method != "GET" or request.headers.get("HX-Request"):
        return
    params = request.GET.copy()
    # The analysis scope travels separately (scope_link adds it to every link); the page number
    # is not worth restoring once records change.
    for key in [key for key in params if key.startswith("scope_") or key == "page"]:
        params.pop(key)
    query = params.urlencode()
    entry = {"query": query, "scope": _scope_signature(request)}
    stored = session.get(LIST_QUERY_SESSION_KEY, {})
    if query and len(query) <= LIST_QUERY_MAX_LENGTH:
        if stored.get(url_name) == entry:
            return
        stored = {key: value for key, value in stored.items() if key != url_name}
        stored[url_name] = entry
        while len(stored) > LIST_QUERY_MAX_ROUTES:
            stored.pop(next(iter(stored)))
    elif url_name in stored:
        stored = {key: value for key, value in stored.items() if key != url_name}
    else:
        return
    session[LIST_QUERY_SESSION_KEY] = stored


def _scope_signature(request) -> str:
    """The analysis scope in effect, so remembered filters are only reused under the same scope."""
    scope = getattr(request, "analysis_scope", None)
    if scope is None:
        return ""
    unit_ids = getattr(scope, "unit_ids", None)
    units = "all" if unit_ids is None else ",".join(sorted(str(unit_id) for unit_id in unit_ids))
    return f"{units}|{getattr(scope, 'content', '')}"


def list_url(request, url_name: str) -> str:
    """The list's URL with the filters the user last applied to it in this session."""
    url = reverse(url_name)
    session = getattr(request, "session", None)
    entry = (session.get(LIST_QUERY_SESSION_KEY, {}) if session is not None else {}).get(url_name)
    # Filters chosen under another analysis scope (a unit or project outside it) are not reused.
    if not isinstance(entry, dict) or entry.get("scope") != _scope_signature(request):
        return url
    return f"{url}?{entry['query']}" if entry.get("query") else url


def management_navigation_state(
    request, *, compliance_access: bool = False, allows=_allow_all
) -> dict[str, object]:
    resolver_match = getattr(request, "catalog_navigation_match", None) or getattr(
        request, "resolver_match", None
    )
    if resolver_match is None:
        return _empty_state()
    owner = ROUTES.get((resolver_match.namespace or "", resolver_match.url_name or ""))
    if owner is None:
        return _empty_state()

    item = ITEMS[owner.item]
    if owner.item == "planning" and getattr(request, "planning_perspective", "") == "tactical":
        item = ITEMS["tactical-planning"]
    nav_section = "" if item.pinned else (item.section or "")
    state = {
        "section": item.section or "",
        "area": item.area or "",
        "branch": item.branch or "",
        "item": item.key,
        "local_item": owner.local_item or item.key,
        "local_navigation": {},
        "breadcrumbs": [],
    }
    if item.key == "index":
        return state

    breadcrumbs: list[dict[str, str | bool]] = [
        {"label": gettext("Management area"), "url": reverse("management:index")}
    ]
    if nav_section:
        breadcrumbs.append(
            {
                "label": SECTIONS[nav_section],
                **(
                    {"url": reverse(f"management:{nav_section}-overview")}
                    if nav_section in OVERVIEW_SECTIONS and item.key != f"{nav_section}-overview"
                    else {}
                ),
            }
        )

    if item.area:
        area_label, area_url_name = AREAS[item.area]
        breadcrumbs.append({"label": area_label, "url": reverse(area_url_name)})

    if item.branch:
        breadcrumbs.append({"label": BRANCHES[item.branch]})

    route_name = f"{resolver_match.namespace}:{resolver_match.url_name}" if resolver_match.namespace else ""
    if owner.current_label is None:
        breadcrumbs.append({"label": item.label, "current": True})
        if route_name == item.url_name:
            _remember_list_query(request, item.url_name)
    else:
        breadcrumbs.append({"label": item.label, "url": list_url(request, item.url_name)})
        for parent_label, parent_url_name in owner.parents:
            breadcrumbs.append({"label": parent_label, "url": list_url(request, parent_url_name)})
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

    if getattr(request, "catalog_breadcrumbs", None):
        breadcrumbs = breadcrumbs[:-1] + request.catalog_breadcrumbs
    state["breadcrumbs"] = breadcrumbs
    state["local_navigation"] = _local_navigation(state, compliance_access=compliance_access)
    if item.key == "architecture":
        state["breadcrumbs"], state["local_navigation"] = _architecture_navigation(
            request, resolver_match, breadcrumbs
        )
    local = state["local_navigation"]
    for level in ("primary", "secondary"):
        if level in local:
            local[level] = [link for link in local[level] if navigation_readable(link["key"], allows)]
    availability = getattr(request, "module_availability", None)
    if availability is not None:
        from core.module_access import MODULES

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
    "planning-authorization-evidence",
    "planning-review-create",
    "planning-review-edit",
    "planning-improvement-create",
    "planning-improvement-verify",
):
    _route("management", _pdca_route, "planning", current_label=gettext_lazy("PDCA and commitments"))


for _grc_route, _grc_label in (
    ("risk-program", gettext_lazy("Organizational program")),
    ("risk-admit", gettext_lazy("Include in organizational program")),
    ("risk-treatment", gettext_lazy("Risk treatment")),
    ("risk-referral-download", gettext_lazy("Deliberation document")),
    ("grc-report-list", gettext_lazy("Periodic IT reports")),
    ("grc-profile-edit", gettext_lazy("Configure Report Template")),
    ("grc-report-create", gettext_lazy("Prepare Report")),
    ("grc-report-edit", gettext_lazy("Edit Report")),
    ("grc-report-detail", gettext_lazy("Periodic report")),
    ("grc-report-download", gettext_lazy("Report file")),
    ("grc-report-action", gettext_lazy("Track report")),
    ("grc-correspondence-download", gettext_lazy("Communication document")),
):
    _route("management", _grc_route, "risks", current_label=_grc_label)

_route(
    "compliance",
    "baseline-procedures",
    "compliance-programs",
    current_label=gettext_lazy("Test procedures"),
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="baseline.program.code",
            url_arg_sources=("baseline.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Baseline"),
            "compliance:baseline-detail",
            label_source="baseline.revision",
            label_prefix=gettext_lazy("Baseline r"),
            url_arg_sources=("baseline.pk",),
        ),
    ),
)
_route(
    "compliance",
    "test-revisions",
    "compliance-programs",
    current_label=gettext_lazy("Review of the procedure"),
    context_parents=(
        BreadcrumbSpec(
            gettext_lazy("Program"),
            "compliance:program-detail",
            label_source="test.program_control.baseline.program.code",
            url_arg_sources=("test.program_control.baseline.program_id",),
        ),
        BreadcrumbSpec(
            gettext_lazy("Baseline"),
            "compliance:baseline-detail",
            label_source="test.program_control.baseline.revision",
            label_prefix=gettext_lazy("Baseline r"),
            url_arg_sources=("test.program_control.baseline_id",),
        ),
    ),
)
_route(
    "compliance",
    "finding-disposition",
    "compliance-findings",
    current_label=gettext_lazy("Finding disposition"),
    context_parents=(_finding_parent,),
)
_route("compliance", "assessment-rta", "compliance", current_label=gettext_lazy("Audit test report"))

# ppm-dashboard redirects to the project list; the other pages name their subject or form.
for _ppm_route, _ppm_label_source in (
    ("ppm-dashboard", None),
    ("ppm-create", "title"),
    ("ppm-detail", "subject"),
    ("ppm-edit", "title"),
    ("ppm-action", "subject"),
):
    _route(
        "management",
        _ppm_route,
        "projects",
        current_label=gettext_lazy("Programs and portfolios"),
        label_source=_ppm_label_source,
    )

for _release_route in (
    "release-list",
    "release-workspace",
    "release-record",
    "release-detail",
    "release-create",
    "release-edit",
    "release-action",
    "release-version-create",
    "release-version-edit",
    "release-version-download",
    "release-project-create",
):
    _route("management", _release_route, "releases", current_label=gettext_lazy("Releases"))

for _acquisition_route in (
    "catalog-list",
    "catalog-create",
    "catalog-edit",
    "catalog-detail",
    "profile-create",
    "profile-edit",
    "upload",
    "version",
    "download",
    "template",
    "items",
    "item-edit",
    "resolve",
):
    _route("management", f"acquisition-{_acquisition_route}", "acquisition-catalogs")

_route("management", "acquisition-item-detail", "acquisition-items")
_route("management", "acquisition-execution-command", "acquisition-items")

_route("management", "acquisition-items", "acquisition-items")

_route("management", "acquisition-item-edit", "acquisition-items")

_route("management", "planning-tactical-list", "tactical-planning")
_route("management", "planning-tactical-detail", "tactical-planning", label_source="cycle.code")
_route("management", "planning-strategy-detail", "planning", label_source="cycle.code")
_route(
    "management",
    "planning-next-tactical",
    "tactical-planning",
    current_label=gettext_lazy("Create next tactical plan"),
)

for _tactical_route in (
    "planning-tactical-list",
    "planning-tactical-detail",
    "planning-next-tactical",
    "planning-tactical-create",
    "planning-handover",
    "planning-assessment-consolidate",
    "planning-solution-select",
    "planning-allocation-create",
    "planning-allocation-edit",
    "planning-allocation-delete",
    "planning-value-list",
    "planning-value-create",
    "planning-value-detail",
    "planning-value-edit",
    "planning-value-command",
    "planning-lot-command",
    "planning-value-refer",
    "planning-benefit-review",
    "planning-action-projects",
    "planning-action-project-create",
):
    if ("management", _tactical_route) in ROUTES:
        ROUTES[("management", _tactical_route)] = replace(
            ROUTES[("management", _tactical_route)], item="tactical-planning", local_item=""
        )

for _value_route in (
    "planning-value-list",
    "planning-value-create",
    "planning-value-detail",
    "planning-value-edit",
    "planning-value-command",
    "planning-lot-command",
    "planning-value-refer",
    "planning-benefit-review",
    "planning-allocation-create",
    "planning-allocation-edit",
    "planning-allocation-delete",
):
    ROUTES[("management", _value_route)] = replace(
        ROUTES[("management", _value_route)], local_item="planning-value"
    )


def compatible_scope_filter(request, path, key, values, scope):
    """Retain dependent IDs only when authorized and still inside the new scope."""
    from uuid import UUID

    from core.permissions import authorized_queryset
    from core.unit_scope import available_management_units

    try:
        ids = {str(UUID(value)) for value in values if value}
    except (ValueError, TypeError, AttributeError):
        return False
    if not ids:
        return True
    if key == "unit":
        queryset = available_management_units(request.user).filter(pk__in=ids)
        if scope.unit_ids is not None:
            queryset = queryset.filter(pk__in=scope.unit_ids)
    else:
        if key == "program" and "/compliance/" in path:
            from compliance.permissions import authorized_programs

            queryset = authorized_programs(request.user)
        elif key == "contract":
            from governance.models import Contract

            queryset = authorized_queryset(Contract.objects.all(), request.user)
        else:
            from work.ppm_services import visible

            queryset = visible(request.user, key)
        queryset = queryset.filter(pk__in=ids).filter(scope.query())
    return queryset.distinct().count() == len(ids)
