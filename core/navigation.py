from __future__ import annotations

from dataclasses import dataclass, replace
from functools import wraps
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.urls import path, reverse
from django.utils.translation import gettext, gettext_lazy

from core.models import CONFIGURATION_CAPABILITIES, CapabilityCode
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    CapabilityGrants,
    authorized_queryset,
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
        # The planning record pages still live under the retired tactical list's prefix.
        base = reverse("management:planning-cycle-create").removesuffix("create/")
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
    url_args: tuple = ()


@dataclass(frozen=True)
class BreadcrumbSpec:
    label: str
    url_name: str = ""
    label_source: str = ""
    label_prefix: str = ""
    url_arg_sources: tuple[str, ...] = ()
    url_query: str = ""
    url_query_sources: tuple[tuple[str, str], ...] = ()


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
    "grc": gettext_lazy("Risks and compliance"),
    "management": gettext_lazy("Management"),
    "portfolio": gettext_lazy("Portfolio"),
    "transparency": gettext_lazy("Transparency"),
    "operation": gettext_lazy("Data"),
    "settings": gettext_lazy("Settings"),
}

SECTION_ICONS = {
    "governance": "governance",
    "grc": "audit",
    "management": "briefcase",
    "portfolio": "chart",
    "transparency": "publication",
    "operation": "queue",
    "settings": "settings",
}

AREAS = {
    "compliance": (gettext_lazy("Compliance"), "compliance:dashboard"),
}

BRANCHES = {
    "compliance-assessment": gettext_lazy("Control assessment"),
    "compliance-external-audit": gettext_lazy("Audit"),
    "compliance-results": gettext_lazy("Findings"),
}

# The label used both in the local navigation and in contextual help.
PREPARE_LABEL = gettext_lazy("Prepare")


def help_navigation_destination(user, key):
    """A current navigation path; authorization and module availability gate its link."""
    from compliance.permissions import can_access_compliance
    from core.module_access import current_availability

    item = ITEMS[key]
    labels = [SECTIONS[item.section]] if item.section else []
    if item.area:
        labels.append(AREAS[item.area][0])
    label = PREPARE_LABEL if key == "compliance-programs" else item.label
    if not labels or str(labels[-1]) != str(label):
        labels.append(label)
    return {
        "label": " → ".join(map(str, labels)),
        "url": reverse(item.url_name)
        if can_read_navigation(user, key)
        and (item.area != "compliance" or can_access_compliance(user))
        and current_availability().route_enabled(item.url_name)
        else "",
    }


OVERVIEW_SECTIONS = ("governance", "grc", "management", "portfolio", "transparency", "operation")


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
        "planning", gettext_lazy("IT planning"), "management:planning-list", "management", icon="target"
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
        "compliance:dashboard",
        "grc",
        "compliance",
        icon="check-circle",
    ),
    "risks": NavigationItem("risks", gettext_lazy("Risks"), "management:risk-list", "grc", icon="risk"),
    "indicators": NavigationItem(
        "indicators",
        gettext_lazy("Indicators and SLAs"),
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
        gettext_lazy("Supplier performance"),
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
        gettext_lazy("Configuration items"),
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
        "transparency",
        icon="publication",
    ),
    "pages": NavigationItem(
        "pages",
        gettext_lazy("Organizational pages"),
        "management:page-list",
        "transparency",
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
        gettext_lazy("Exports"),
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
        "grc",
        icon="audit",
    ),
    "notifications": NavigationItem(
        "notifications", gettext_lazy("Notifications"), "management:notification-list"
    ),
    "help": NavigationItem("help", gettext_lazy("Help Center"), "management:help"),
    "my-access": NavigationItem("my-access", gettext_lazy("My access"), "management:my-access"),
    "my-mcp-keys": NavigationItem("my-mcp-keys", gettext_lazy("My MCP keys"), "management:my-mcp-keys"),
    "compliance-dashboard": NavigationItem(
        "compliance-dashboard",
        gettext_lazy("Summary"),
        "compliance:dashboard",
        "grc",
        "compliance",
    ),
    "compliance-programs": NavigationItem(
        "compliance-programs",
        gettext_lazy("Programs and baselines"),
        "compliance:program-list",
        "grc",
        "compliance",
    ),
    "compliance-exceptions": NavigationItem(
        "compliance-exceptions",
        gettext_lazy("Exceptions"),
        "compliance:exception-list",
        "grc",
        "compliance",
    ),
    "compliance-campaigns": NavigationItem(
        "compliance-campaigns",
        gettext_lazy("Campaigns"),
        "compliance:campaign-list",
        "grc",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-assessments": NavigationItem(
        "compliance-assessments",
        gettext_lazy("Control assessments"),
        "compliance:assessment-list",
        "grc",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-evidence": NavigationItem(
        "compliance-evidence",
        gettext_lazy("Evidence"),
        "compliance:evidence-list",
        "grc",
        "compliance",
        "compliance-assessment",
    ),
    "compliance-external-audits": NavigationItem(
        "compliance-external-audits",
        gettext_lazy("External audits"),
        "compliance:external-audit-engagement-list",
        "grc",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-external-reports": NavigationItem(
        "compliance-external-reports",
        gettext_lazy("Audit reports"),
        "compliance:external-report-list",
        "grc",
        "compliance",
        "compliance-external-audit",
    ),
    "compliance-findings": NavigationItem(
        "compliance-findings",
        gettext_lazy("Findings and actions"),
        "compliance:finding-list",
        "grc",
        "compliance",
        "compliance-results",
    ),
    # Its module key predates the move from Operation › Exports; stored module settings keep it.
    "compliance-reports": NavigationItem(
        "compliance-reports",
        gettext_lazy("Compliance reports"),
        "compliance:report-list",
        "grc",
        "compliance",
    ),
    "settings-overview": NavigationItem(
        "settings-overview", gettext_lazy("Settings"), "management:settings-overview", "settings"
    ),
    "settings-modules": NavigationItem(
        "settings-modules", gettext_lazy("Modules and menus"), "management:module-settings", "settings"
    ),
    "settings-users": NavigationItem(
        "settings-users", gettext_lazy("Users"), "management:user-list", "settings"
    ),
    "settings-api-access": NavigationItem(
        "settings-api-access", gettext_lazy("API and MCP access"), "management:api-access", "settings"
    ),
    "settings-roles": NavigationItem(
        "settings-roles", gettext_lazy("Roles and permissions"), "management:access-role-list", "settings"
    ),
    "settings-units": NavigationItem(
        "settings-units", gettext_lazy("Organizational units"), "management:unit-list", "settings"
    ),
    "integrations": NavigationItem(
        "integrations", gettext_lazy("Integrations"), "management:integration-list", "settings"
    ),
    "settings-email": NavigationItem(
        "settings-email", gettext_lazy("E-mail service"), "management:email-settings", "settings"
    ),
    "reference-values": NavigationItem(
        "reference-values", gettext_lazy("Auxiliary lists"), "management:reference-value-list", "settings"
    ),
    "settings-calendar": NavigationItem(
        "settings-calendar", gettext_lazy("Institutional calendar"), "management:flow-calendar", "settings"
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
    )
    # Integration administrators configure executors (governance.services.releases.can_configure_executors).
    + _read(_CODE.SETTINGS_INTEGRATIONS_MANAGE, action="update"),
    "guiding_documents": _GOVERNANCE_READ,
    "architecture": _read(_CODE.ARCHITECTURE_MANAGE, _CODE.ARCHITECTURE_REVIEW),
    "decisions": _read(_CODE.GOVERNANCE_MANAGE),
    "organization": _GOVERNANCE_READ
    + _read(_CODE.SETTINGS_UNITS_MANAGE, global_only=True)
    + _read(_CODE.SETTINGS_REFERENCE_DATA_MANAGE, action="update", global_only=True),
    "risks": _read(_CODE.GOVERNANCE_MANAGE, _CODE.COMPLIANCE_VIEW, _CODE.COMPLIANCE_ASSURANCE_READ),
    "risk-program": _read(_CODE.GOVERNANCE_MANAGE, _CODE.COMPLIANCE_VIEW, _CODE.COMPLIANCE_ASSURANCE_READ),
    "risk-reports": _read(_CODE.GOVERNANCE_MANAGE, _CODE.COMPLIANCE_VIEW, _CODE.COMPLIANCE_ASSURANCE_READ),
    "risk-policies": _read(_CODE.GOVERNANCE_MANAGE),
    "risk-catalogs": _read(_CODE.GOVERNANCE_MANAGE, _CODE.COMPLIANCE_VIEW, _CODE.COMPLIANCE_ASSURANCE_READ),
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
    # Only people who may prepare drafts see the picker; readers keep the register.
    "publication-sources": _read(_CODE.PUBLICATIONS_PREPARE, action="create")
    + _read(_CODE.PUBLICATIONS_PREPARE, action="update"),
    "pages": _read(_CODE.PAGES_MANAGE, _CODE.PUBLICATIONS_REVIEW, _CODE.AUDIT_VIEW, global_only=True),
    "imports": _read(_CODE.CONTRACT_IMPORT_VIEW, _CODE.CONTRACT_IMPORT_MANAGE, global_only=True)
    + _read(_CODE.SCF_CATALOG_IMPORT, global_only=True),
    "exports": _read(
        _CODE.CONTRACTS_MANAGE,
        _CODE.TASKS_MANAGE,
        _CODE.GOVERNANCE_MANAGE,
        _CODE.COMPLIANCE_VIEW,
        _CODE.COMPLIANCE_ASSURANCE_READ,
        _CODE.BUDGET_MANAGE,
        action="export",
    ),
    "settings-calendar": _read(_CODE.SETTINGS_FLOWS_MANAGE, global_only=True),
    # Integration settings holders read the queue limited to integration jobs (core.jobs.visible_jobs).
    "jobs": _read(
        _CODE.JOBS_VIEW,
        _CODE.SETTINGS_INTEGRATIONS_VIEW,
        _CODE.SETTINGS_INTEGRATIONS_MANAGE,
        global_only=True,
    ),
    "audit": _read(_CODE.AUDIT_VIEW, global_only=True),
}

# Entries that open a sibling page when their own page is unreadable.
NAVIGATION_FALLBACKS = {"products": "applications"}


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

# List destinations requiring a global, local, or contextual entry; nav_path(list_destination=True)
# adds them. The information architecture test compares this registry with the HTML routes.
NAVIGABLE_LIST_DESTINATIONS: set[str] = set()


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


def nav_path(
    route,
    view,
    kwargs=None,
    *,
    name: str,
    item: str,
    namespace: str = "management",
    label: str | None = None,
    list_destination: bool = False,
    **owner,
):
    """A URL pattern and the navigation entry that owns it: its menu item, breadcrumb and labels."""
    _route(namespace, name, item, label, **owner)
    if list_destination:
        NAVIGABLE_LIST_DESTINATIONS.add(f"{namespace}:{name}")
    return path(route, view, kwargs, name=name)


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


def command_palette_destinations(
    sections, *, show_settings: bool, pinned=(), allows=_allow_all, availability=None
) -> list[dict[str, str]]:
    """Flatten the permitted sidebar navigation, and the tabs of its GRC areas, into quick-navigation entries."""
    destinations = []
    for item in pinned:
        destinations.append(
            {"label": str(item["label"]), "url": item["url"], "section": "", "icon": item["icon"]}
        )
    for section in sections:
        for item in section["items"]:
            icon = item["icon"] or section["icon"]
            destinations.append(
                {
                    "label": str(item["label"]),
                    "url": item["url"],
                    "section": str(section["label"]),
                    "icon": icon,
                }
            )
            # The menu entry is only listed with compliance access, so its tabs may assume it.
            tabs = [_local_link(key, active=False) for key in PALETTE_TABS.get(item["key"], ())]
            for tab in _visible_links(tabs, allows=allows, availability=availability, compliance_access=True):
                # Under its own name too when the menu entry opens it (the compliance dashboard).
                destinations.append(
                    {
                        "label": str(tab["label"]),
                        "url": tab["url"],
                        "section": str(item["label"]),
                        "icon": icon,
                    }
                )
                for route in PALETTE_PAGES.get(tab["key"], ()):
                    url = reverse(route)
                    if availability is None or availability.url_enabled(url):
                        label = ROUTES[tuple(route.split(":"))].current_label
                        destinations.append(
                            {"label": str(label), "url": url, "section": str(item["label"]), "icon": icon}
                        )
    if show_settings:
        destinations.append(
            {
                "label": str(SECTIONS["settings"]),
                "url": reverse("management:settings-overview"),
                "section": "",
                "icon": "settings",
            }
        )
    for key, icon in (("notifications", "bell"), ("help", "help"), ("my-access", "lock")):
        item = ITEMS[key]
        destinations.append(
            {"label": str(item.label), "url": reverse(item.url_name), "section": "", "icon": icon}
        )
    # Reuse only already-authorized destinations; task language adds no queries or access grants.
    task_terms = {
        reverse("management:contract-list"): gettext("Renew contracts; close contracts; contract deductions"),
        reverse("management:indicator-list"): gettext(
            "Measure indicators; record results; initial partial period"
        ),
        reverse("management:planning-list"): gettext(
            "IT planning; strategic plan; tactical plan; PDTI; monitor plans; request coverage; approve plans"
        ),
        reverse("management:risk-list"): gettext("Treat risks; record external decisions"),
        reverse("management:decision-list"): gettext(
            "Governance decisions; deliberations; oversight follow-up"
        ),
        reverse("management:guiding-document-list"): gettext(
            "Guiding documents; policies; PDTI; PEI; revisions"
        ),
        reverse("management:continuity-list"): gettext("Continuity plans; RTO; RPO; BIA; recovery exercises"),
        reverse("management:change-list"): gettext(
            "Change requests; CAB; impact assessment; post-implementation review"
        ),
        reverse("management:release-list"): gettext(
            "Releases; deployments; stage approval; rollback; versions"
        ),
        reverse("management:publication-list"): gettext(
            "Publications; public portal; transparency; editorial review"
        ),
        reverse("compliance:external-audit-engagement-list"): gettext(
            "Respond to external audits; register reports and findings"
        ),
        reverse("compliance:finding-list"): gettext("Correct nonconformities; verify corrections"),
        reverse("compliance:program-list"): gettext(
            "Prepare controls; request exceptions; assess compliance"
        ),
    }
    for destination in destinations:
        destination["keywords"] = task_terms.get(destination["url"], "")
    from .journeys import search_terms

    intentions = search_terms()
    for destination in destinations:
        destination["keywords"] = "; ".join(
            filter(None, (destination["keywords"], intentions.get(destination["url"], "")))
        )
    return destinations


def command_palette_actions(*, allows=_allow_all, availability=None) -> list[dict[str, str]]:
    """What the palette offers to do: create the records the user may create, change the scope or the theme.

    Entries with an ``action`` instead of a ``url`` run in the page (command-palette.js).
    """
    section = gettext("Actions")
    actions = []
    for route, capability in (
        ("task-create", CapabilityCode.TASKS_MANAGE),
        ("risk-create", CapabilityCode.GOVERNANCE_MANAGE),
        ("planning-cycle-create", CapabilityCode.PLANNING_MANAGE),
    ):
        name = f"management:{route}"
        permitted = allows(capability, "create", False) and (
            route != "planning-cycle-create" or allows(capability, "update", False)
        )
        if permitted and (availability is None or availability.route_enabled(name)):
            url = reverse(name)  # Loads the URLconf, which registers the route labels.
            label = ROUTES[("management", route)].current_label
            actions.append({"label": str(label), "url": url, "section": section, "icon": "plus"})
    return actions + [
        {
            "label": gettext("Change analysis scope"),
            "action": "scope",
            "section": section,
            "icon": "organization",
        },
        {
            "label": gettext("Switch to light theme"),
            "action": "theme:light",
            "section": section,
            "icon": "sun",
        },
        {
            "label": gettext("Switch to dark theme"),
            "action": "theme:dark",
            "section": section,
            "icon": "moon",
        },
        {
            "label": gettext("Use the system theme"),
            "action": "theme:system",
            "section": section,
            "icon": "monitor",
        },
    ]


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


# The help page section that explains each destination; the topbar help link opens it. A tab without
# its own entry uses its menu entry's section.
HELP_ANCHORS = {
    "tasks": "#work",
    "my-access": "#access",
    "my-mcp-keys": "#access",
    "governance-overview": "#governance",
    "guiding_documents": "#documents",
    "architecture": "#catalogs",
    "decisions": "#governance",
    "organization": "#governance",
    "grc-overview": "#governance",
    "risks": "#governance",
    "compliance": "#compliance",
    "compliance-dashboard": "#compliance",
    "compliance-programs": "#compliance",
    "compliance-exceptions": "#compliance",
    "compliance-reports": "#compliance",
    "compliance-campaigns": "#assessments",
    "compliance-assessments": "#assessments",
    "compliance-evidence": "#assessments",
    "compliance-external-audits": "#audits",
    "compliance-external-reports": "#audits",
    "compliance-findings": "#audits",
    "management-overview": "#planning",
    "planning": "#planning",
    "planning-value": "#demands",
    "finance": "#finance",
    "service-management": "#pdca",
    "releases": "#changes",
    "indicators": "#indicators",
    "changes": "#changes",
    "continuity": "#continuity",
    "supplier-performance": "#contracts",
    "topology": "#catalogs",
    "portfolio-overview": "#catalogs",
    "projects": "#work",
    "services": "#catalogs",
    "products": "#catalogs",
    "applications": "#catalogs",
    "configuration-items": "#catalogs",
    "processes": "#catalogs",
    "suppliers": "#contracts",
    "acquisition-items": "#demands",
    "acquisition-catalogs": "#demands",
    "contracts": "#contracts",
    "contract-reviews": "#indicators",
    "transparency-overview": "#publication",
    "operation-overview": "#files",
    "publications": "#publication",
    "pages": "#publication",
    "imports": "#files",
    "exports": "#files",
    "jobs": "#operations",
    "audit": "#operations",
    "notifications": "#operations",
    "settings-overview": "#administration",
    "settings-modules": "#administration",
    "settings-users": "#administration",
    "settings-api-access": "#administration",
    "settings-roles": "#administration",
    "settings-units": "#administration",
    "reference-values": "#administration",
    "settings-calendar": "#administration",
    "settings-email": "#administration",
    "integrations": "#glpi",
}

LOCAL_ITEMS = {
    "risk-catalogs": NavigationItem(
        "risk-catalogs", gettext_lazy("SCF catalogs"), "management:scf-reference-list"
    ),
    "risk-program": NavigationItem(
        "risk-program", gettext_lazy("Sectoral IT risk matrix"), "management:risk-program"
    ),
    "risk-reports": NavigationItem(
        "risk-reports", gettext_lazy("Periodic reports"), "management:grc-report-list"
    ),
    "risk-policies": NavigationItem(
        "risk-policies", gettext_lazy("Risk policies"), "management:risk-policy-list"
    ),
    "planning-objectives": NavigationItem(
        "planning-objectives", gettext_lazy("Strategic IT objectives"), "management:objective-list"
    ),
    "planning-value": NavigationItem(
        "planning-value",
        gettext_lazy("Demands and value"),
        "management:planning-value-list",
        url_args=("needs",),
    ),
    "contract-reviews": NavigationItem(
        "contract-reviews", gettext_lazy("Contract execution monitoring"), "management:contract-review-list"
    ),
    "publication-sources": NavigationItem(
        "publication-sources", gettext_lazy("Prepare content"), "management:publication-source-list"
    ),
}

RISK_TABS = ("risk-program", "risk-reports", "risk-policies", "risk-catalogs")
# Tabs the quick navigation lists under their menu entry.
PALETTE_TABS = {
    "compliance": tuple(key for key, entry in ITEMS.items() if entry.area == "compliance" and not entry.icon),
    "risks": RISK_TABS,
    "planning": ("planning-objectives", "planning-value"),
}
# Lists reached from a tab that people look for by their own name, listed after it.
PALETTE_PAGES = {
    "compliance-dashboard": ("compliance:awaiting-decision-list",),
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
        "url": reverse(item.url_name, args=url_args or item.url_args),
        "active": active,
        "mobile_current": active if mobile_current is None else mobile_current,
    }


def _local_navigation(state: dict[str, object]) -> dict[str, object]:
    item = str(state["item"])
    local_item = str(state["local_item"])
    area = str(state["area"])
    branch = str(state["branch"])

    if item == "risks":
        return {
            "label": ITEMS[item].label,
            "primary": [
                _local_link(
                    "risks", label=gettext("Institutional risk register"), active=local_item == "risks"
                ),
                *(_local_link(key, active=local_item == key) for key in RISK_TABS),
            ],
            "secondary": [],
        }

    if item == "planning":
        return {
            "label": ITEMS[item].label,
            "primary": [
                _local_link(
                    "planning-cycles",
                    item_key="planning",
                    label=gettext("Cycles"),
                    active=local_item not in {"planning-objectives", "planning-value"},
                ),
                _local_link("planning-objectives", active=local_item == "planning-objectives"),
                _local_link("planning-value", active=local_item == "planning-value", url_args=("needs",)),
            ],
            "secondary": [],
        }

    if area == "compliance":
        local_labels = {
            "compliance-external-audits": gettext("Audits"),
        }
        # Exceptions belong to the programs: they share its tab, as each branch shares one.
        programs = ("compliance-programs", "compliance-exceptions")
        group = (
            programs
            if local_item in programs
            else [
                entry.key
                for entry in ITEMS.values()
                if entry.area == area and entry.branch == branch and branch
            ]
        )
        secondary = [_local_link(key, label=local_labels.get(key), active=local_item == key) for key in group]
        if len(secondary) < 2:
            secondary = []
        branch_items = {
            "compliance-assessment": "compliance-campaigns",
            "compliance-external-audit": "compliance-external-audits",
            "compliance-results": "compliance-findings",
        }
        primary = [
            _local_link("compliance-dashboard", active=local_item == "compliance-dashboard"),
            _local_link(
                "compliance-programs",
                label=PREPARE_LABEL,
                active=local_item in programs,
                mobile_current=local_item in programs and not secondary,
            ),
        ]
        for key, item_key in branch_items.items():
            primary.append(
                _local_link(
                    key,
                    item_key=item_key,
                    label={
                        "compliance-assessment": gettext("Assess"),
                        "compliance-external-audit": gettext("External audits"),
                        "compliance-results": gettext("Findings and actions"),
                    }[key],
                    active=branch == key,
                    mobile_current=branch == key and not secondary,
                )
            )
        primary.append(
            _local_link(
                "compliance-reports", label=gettext("Reports"), active=local_item == "compliance-reports"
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
    from governance.services.architecture import RESOURCES

    route = match.url_name
    kind = match.kwargs.get("kind", "snapshots" if route == "architecture-capture" else "elements")
    resource = RESOURCES.get(kind)
    if resource is None:
        return breadcrumbs, {}
    can_read = has_action_capability(request.user, CapabilityCode.ARCHITECTURE_MANAGE, "read")
    current = "matrices" if route == "architecture-matrices" else kind
    availability = getattr(request, "module_availability", None)
    planning_enabled = availability is None or availability.enabled("planning-cycles")
    links = [
        {
            "key": f"architecture-{key}",
            "label": definition[1],
            "url": reverse("management:architecture-list", args=[key]),
            "active": current == key,
            "mobile_current": current == key,
        }
        for key, definition in RESOURCES.items()
        if planning_enabled or key not in {"scenarios", "transitions"} or current == key
    ]
    links.append(
        {
            "key": "architecture-matrices",
            "label": gettext("TOGAF views and matrices"),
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
        return crumbs + [{"label": gettext("TOGAF views and matrices"), "current": True}], navigation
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
        "architecture-delete": gettext("Delete draft"),
        "architecture-import": gettext("Import architecture"),
        "architecture-sync": gettext("Import from catalogs"),
        "architecture-bulk-verify": gettext("Bulk verify"),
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
    # and the search text are not worth restoring once records change. A narrowed coverage is a
    # filter of the list, kept like the others.
    from core.unit_scope import coverage_filter_shown

    coverage = params.get("scope_content", "all") if coverage_filter_shown(request) else "all"
    for key in [key for key in params if key.startswith("scope_") or key in ("page", "q")]:
        params.pop(key)
    if coverage != "all":
        params["scope_content"] = coverage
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
    return units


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

    # Keep finding URLs and module permissions, but place record pages under their source.
    # Views set this only after loading a finding the reader is authorized to access.
    if owner.item == "compliance-findings" and owner.current_label is not None and resolver_match.kwargs:
        source = getattr(request, "finding_navigation_source", "compliance-assessments")
        owner = replace(owner, item=source)

    item = ITEMS[owner.item]
    nav_section = "" if item.pinned else (item.section or "")
    local_key = owner.local_item or item.key
    state = {
        "help_anchor": HELP_ANCHORS.get(local_key, HELP_ANCHORS.get(item.key, "")),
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

    availability = getattr(request, "module_availability", None)
    breadcrumbs: list[dict[str, str | bool]] = [
        {"label": gettext("Management area"), "url": reverse("management:index")}
    ]
    if nav_section and not (owner.current_label is None and str(SECTIONS[nav_section]) == str(item.label)):
        overview_route = f"management:{nav_section}-overview"
        link_overview = (
            nav_section in OVERVIEW_SECTIONS
            and item.key != f"{nav_section}-overview"
            and (availability is None or availability.route_enabled(overview_route))
        )
        breadcrumbs.append(
            {
                "label": SECTIONS[nav_section],
                **({"url": reverse(overview_route)} if link_overview else {}),
            }
        )

    if item.area:
        area_label, area_url_name = AREAS[item.area]
        # The same entry the sidebar links; a disabled module is named without a link.
        area_url = (
            availability.destination(item.area, compliance_access=compliance_access)
            if availability is not None
            else reverse(area_url_name)
        )
        breadcrumbs.append({"label": area_label, **({"url": area_url} if area_url else {})})

    # The branch (e.g. "Assess") is already the active local tab; repeating it as an unlinked crumb
    # only lengthened the trail.

    route_name = f"{resolver_match.namespace}:{resolver_match.url_name}" if resolver_match.namespace else ""
    if owner.current_label is None:
        breadcrumbs.append({"label": item.label, "current": True})
        if route_name == item.url_name:
            _remember_list_query(request, item.url_name)
    else:
        # A page reached from elsewhere (a task, a notification) may sit under a list its reader
        # cannot open or a disabled sibling module: name the list without linking to a refusal.
        item_enabled = availability is None or availability.route_enabled(item.url_name)
        breadcrumbs.append(
            {
                "label": item.label,
                **(
                    {"url": list_url(request, item.url_name)}
                    if item_enabled and navigation_readable(item.key, allows)
                    else {}
                ),
            }
        )
        for parent_label, parent_url_name in owner.parents:
            parent_enabled = availability is None or availability.route_enabled(parent_url_name)
            breadcrumbs.append(
                {
                    "label": parent_label,
                    **({"url": list_url(request, parent_url_name)} if parent_enabled else {}),
                }
            )
        for parent in owner.context_parents:
            breadcrumbs.append(
                {
                    "label": parent.label,
                    "label_source": parent.label_source,
                    "label_prefix": parent.label_prefix,
                    "url_name": parent.url_name,
                    "url_arg_sources": parent.url_arg_sources,
                    "url_query": parent.url_query,
                    "url_query_sources": parent.url_query_sources,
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
    state["local_navigation"] = _local_navigation(state)
    if item.key == "architecture":
        state["breadcrumbs"], state["local_navigation"] = _architecture_navigation(
            request, resolver_match, breadcrumbs
        )
    # A page whose URL names a record (its detail or a page under it) keeps the eyebrow, which carries the record's
    # code; elsewhere the breadcrumb already names the menu.
    page_match = getattr(request, "resolver_match", None)
    state["record_page"] = bool(page_match and page_match.captured_kwargs)
    local = state["local_navigation"]
    availability = getattr(request, "module_availability", None)
    for level in ("primary", "secondary"):
        if level in local:
            local[level] = _visible_links(
                local[level], allows=allows, availability=availability, compliance_access=compliance_access
            )
    return state


def _visible_links(links, *, allows, availability, compliance_access):
    """The links the reader may open, pointing at the first enabled module page of each."""
    links = [link for link in links if navigation_readable(link["key"], allows)]
    if availability is None:
        return links
    from core.module_access import MODULES

    visible = []
    for link in links:
        key = {"contracts": "contracts-register", "publications": "publications-register"}.get(
            link["key"], link["key"]
        )
        url = (
            availability.destination(key, compliance_access=compliance_access)
            if key in MODULES
            else link["url"]
        )
        if url and availability.url_enabled(url):
            visible.append({**link, "url": url})
    return visible


def compatible_scope_filter(request, path, key, values, scope):
    """Retain dependent IDs only when authorized and still inside the new scope."""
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
