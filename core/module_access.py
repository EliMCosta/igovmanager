"""Global module availability, independent of user permissions."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection
from django.urls import Resolver404, resolve, reverse
from django.utils.translation import gettext, gettext_lazy

from core.navigation import BRANCHES, ITEMS, LOCAL_ITEMS, ROUTES, SECTIONS


@dataclass(frozen=True)
class Module:
    key: str
    label: str
    parent: str = ""
    url_name: str = ""


class ModuleDisabled(PermissionDenied):
    pass


def _catalog():
    modules = {}
    standalone = []

    def add(key, label, parent="", url_name=""):
        modules[key] = Module(key, label, parent, url_name)

    for section, label in SECTIONS.items():
        if section == "settings":
            continue
        group = f"section-{section}"
        add(group, label)
        for item in ITEMS.values():
            if item.section != section or not item.icon:
                continue
            if item.key == "audit":
                # The audit trail is traceability, not a functional area: its own switch, not its section's.
                standalone.append(item)
                continue
            add(item.key, item.label, group, item.url_name)
            if item.key == "compliance":
                for child in ITEMS.values():
                    if child.area != "compliance" or child.key == "compliance":
                        continue
                    if child.branch and child.branch not in modules:
                        add(child.branch, BRANCHES[child.branch], "compliance")
                    add(child.key, child.label, child.branch or "compliance", child.url_name)
            children = {
                "projects": (("ppm", gettext_lazy("Programs and portfolios"), "management:ppm-dashboard"),),
                "planning": (
                    ("planning-cycles", gettext_lazy("Cycles and plans"), item.url_name),
                    (
                        "planning-objectives",
                        LOCAL_ITEMS["planning-objectives"].label,
                        LOCAL_ITEMS["planning-objectives"].url_name,
                    ),
                    # The demand register lists one kind per page, so it has no argument-free entry.
                    ("planning-demands", LOCAL_ITEMS["planning-value"].label, ""),
                ),
                "contracts": (
                    ("contracts-register", gettext_lazy("Contracts"), item.url_name),
                    (
                        "contract-reviews",
                        gettext_lazy("Contract execution monitoring"),
                        LOCAL_ITEMS["contract-reviews"].url_name,
                    ),
                ),
                "publications": (
                    ("publications-register", gettext_lazy("Publications"), item.url_name),
                    (
                        "publication-sources",
                        gettext_lazy("Prepare content"),
                        LOCAL_ITEMS["publication-sources"].url_name,
                    ),
                ),
                # Compliance reports moved to the compliance area under their original module key.
                "exports": (("exports-contracts", gettext_lazy("Contracts"), item.url_name),),
            }.get(item.key, ())
            for key, child_label, url_name in children:
                add(key, child_label, item.key, url_name)
    for item in standalone:
        add(item.key, item.label, "", item.url_name)
    return modules


MODULES = _catalog()
FIXED_ITEMS = frozenset(key for key, item in ITEMS.items() if item.section == "settings" or not item.section)

# Governance, risks and compliance, plus suppliers and contracts. The shared task inbox
# supports GRC decisions and contract follow-up without enabling the rest of Management.
INITIAL_RELEASE_MODULES = frozenset(
    {
        "section-governance",
        "governance-overview",
        "guiding_documents",
        "architecture",
        "decisions",
        "organization",
        "section-grc",
        "grc-overview",
        "risks",
        "compliance",
        "compliance-dashboard",
        "compliance-programs",
        "compliance-exceptions",
        "compliance-assessment",
        "compliance-campaigns",
        "compliance-assessments",
        "compliance-evidence",
        "compliance-external-audit",
        "compliance-external-audits",
        "compliance-external-reports",
        "compliance-results",
        "compliance-findings",
        "compliance-reports",
        "audit",
        "section-management",
        "tasks",
        "section-portfolio",
        "suppliers",
        "contracts",
        "contracts-register",
        "contract-reviews",
    }
)


def default_disabled_module_keys():
    if getattr(settings, "ENABLE_ALL_MODULES_BY_DEFAULT", False):
        return []
    return sorted(set(MODULES) - INITIAL_RELEASE_MODULES)


# Requirements beyond the owning screen: these routes execute another module's work.
HTML_EXTRA_REQUIREMENTS = {
    **{
        ("management", name): ("ppm",)
        for name in ("ppm-dashboard", "ppm-create", "ppm-detail", "ppm-edit", "ppm-action")
    },
    ("management", "project-task-create"): ("tasks",),
    **{
        ("management", name): ("processes",)
        for name in (
            "project-processes",
            "project-process-start",
            "project-process-cancel",
            "project-process-responsibility",
            "flow-run-list",
            "flow-run-start",
            "flow-cancel",
        )
    },
    ("management", "planning-action-project-create"): ("projects",),
    ("management", "release-project-create"): ("projects",),
    ("management", "planning-portfolio"): ("ppm",),
    ("management", "planning-indicator-commitment-sync"): ("indicators",),
    ("management", "planning-copy-controls"): ("compliance-programs",),
    ("management", "project-card-move"): ("tasks",),
    ("management", "task-board-move"): ("tasks",),
    ("management", "project-schedule"): ("tasks",),
    ("management", "import-confirm"): ("contracts-register",),
    ("management", "scf-import-detail"): ("compliance",),
    ("compliance", "finding-action-evidence-upload"): ("compliance-evidence",),
    ("compliance", "finding-action-evidence-remove"): ("compliance-evidence",),
    ("compliance", "finding-link-risks"): ("risks",),
    ("compliance", "external-finding-create"): ("compliance-findings",),
    ("compliance", "assessment-rta"): ("compliance-reports",),
}

PUBLIC_ROUTE_REQUIREMENTS = {
    "services": ("services",),
    "service-detail": ("services",),
    "processes": ("processes",),
    "process-detail": ("processes",),
    "suppliers": ("suppliers",),
    "supplier-detail": ("suppliers",),
    "contracts": ("contracts-register",),
    "contract-detail": ("contracts-register",),
    "contracts-csv": ("contracts-register",),
    "guiding-documents": ("guiding_documents",),
    "guiding-document-detail": ("guiding_documents",),
    "guiding-document-download": ("guiding_documents",),
    "indicators": ("indicators",),
    "indicator-detail": ("indicators",),
    "planning": ("planning-cycles",),
    "planning-detail": ("planning-cycles",),
    "planning-download": ("planning-cycles",),
    "pages": ("pages",),
    "page-detail": ("pages",),
}


def html_requirements(namespace, name):
    if namespace == "public":
        return PUBLIC_ROUTE_REQUIREMENTS.get(name, ())
    # Workflow documentation is also available from its operational module.
    # The view checks the owning feature's read permission and availability.
    if namespace == "management" and name in {
        "process-reference-list",
        "process-reference-detail",
        "process-reference-diagram",
        "process-reference-adopt",
    }:
        return ()
    owner = ROUTES.get((namespace, name))
    if owner is None:
        if namespace in {"management", "compliance"}:
            raise ImproperlyConfigured(
                gettext("Route without module: {value0}:{value1}").format(
                    value0=f"{namespace}", value1=f"{name}"
                )
            )
        return ()
    key = owner.local_item or owner.item
    key = {
        "planning": "planning-cycles",
        "planning-value": "planning-demands",
        "contracts": "contracts-register",
        "publications": "publications-register",
        "exports": "exports-contracts",
        # The risk tabs are pages of the risks module.
        "risk-program": "risks",
        "risk-reports": "risks",
        "risk-policies": "risks",
        "risk-catalogs": "risks",
    }.get(key, key)
    key = {
        ("compliance", "test-revisions"): "compliance-programs",
        ("compliance", "finding-disposition"): "compliance-findings",
        ("compliance", "assessment-rta"): "compliance-assessments",
        # The exports area serves several resources; each export checks its own module
        # (governance.services.export_registry.RESOURCE_MODULES).
        ("management", "export-create"): "exports",
        ("management", "export-list"): "exports",
        ("management", "export-detail"): "exports",
        ("management", "export-download"): "exports",
    }.get((namespace, name), key)
    if key in FIXED_ITEMS:
        return ()
    if key not in MODULES:
        raise ImproperlyConfigured(gettext("Unknown module: {value0}").format(value0=f"{key}"))
    requirements = (key,)
    if key == "planning-demands":
        # Demands become plan needs through cycle campaigns.
        requirements += ("planning-cycles",)
    if namespace == "compliance":
        requirements += ("compliance",)
    return requirements + HTML_EXTRA_REQUIREMENTS.get((namespace, name), ())


class ModuleAvailability:
    def __init__(self, disabled=()):
        self.disabled = frozenset(disabled)

    @classmethod
    def load(cls):
        from core.models import ModuleConfiguration

        disabled = ModuleConfiguration.objects.filter(pk=1).values_list("disabled_keys", flat=True).first()
        return cls(default_disabled_module_keys() if disabled is None else disabled)

    def enabled(self, key):
        while key:
            if key in self.disabled:
                return False
            key = MODULES[key].parent
        return True

    def allows(self, requirements):
        return all(self.enabled(key) for key in requirements)

    def route_enabled(self, name):
        namespace, _, route = name.rpartition(":")
        return self.allows(html_requirements(namespace, route))

    def url_enabled(self, url):
        parts = urlsplit(str(url or ""))
        if parts.netloc or not parts.path.startswith("/"):
            return True
        try:
            match = resolve(parts.path)
        except Resolver404:
            return True
        return self.allows(route_requirements(match))

    def destination(self, key, *, compliance_access=True):
        """First available entry, retaining the catalog's navigation order."""
        if not self.enabled(key) or (key.startswith("compliance") and not compliance_access):
            return ""
        module = MODULES[key]
        if module.url_name and self.route_enabled(module.url_name):
            return reverse(module.url_name)
        for child in MODULES.values():
            if child.parent == key and (
                url := self.destination(child.key, compliance_access=compliance_access)
            ):
                return url
        return ""


_read_availability = ContextVar("read_module_availability", default=None)


@contextmanager
def read_module_availability(*, enabled):
    token = _read_availability.set({} if enabled else None)
    try:
        yield
    finally:
        _read_availability.reset(token)


def invalidate_module_availability(instance):
    if instance._meta.label_lower == "core.moduleconfiguration":
        from core import cache_epochs

        cache_epochs.invalidate("modules")
        snapshot = _read_availability.get()
        if snapshot is not None:
            snapshot.clear()


def current_availability():
    from core import cache_epochs

    snapshot = _read_availability.get()
    if snapshot is not None:
        state = (connection.in_atomic_block, tuple(connection.savepoint_ids))
        if snapshot.get("transaction") != state:
            snapshot.clear()
            snapshot["transaction"] = state
        if connection.needs_rollback:
            snapshot = None
    if snapshot is None or "value" not in snapshot:
        result = cache_epochs.get_or_load("modules", ModuleAvailability.load)
        if snapshot is None:
            return result
        snapshot["value"] = result
    return snapshot["value"]


def availability_for_request(request):
    if _read_availability.get() is not None or not hasattr(request, "module_availability"):
        request.module_availability = current_availability()
    return request.module_availability


def route_requirements(match):
    if match.namespace in {"management", "compliance", "public"}:
        return html_requirements(match.namespace, match.url_name)
    view_class = getattr(match.func, "cls", None)
    if view_class:
        from core.module_api import API_ACTION_REQUIREMENTS, API_EXEMPT_VIEWS, API_MODULES

        identifier = f"{view_class.__module__}.{view_class.__name__}"
        if identifier in API_EXEMPT_VIEWS:
            return ()
        if identifier not in API_MODULES:
            raise ImproperlyConfigured(gettext("API without module: {value0}").format(value0=f"{identifier}"))
        requirements = API_MODULES[identifier]
        # An action's availability is the same for every HTTP method.
        actions = set(getattr(match.func, "actions", {}).values())
        for action in actions:
            requirements += API_ACTION_REQUIREMENTS.get((identifier, action), ())
        return requirements
    if str(getattr(match, "route", "")).startswith("api/v1/"):
        from core.module_api import API_EXEMPT_ROUTES

        if (match.namespace, match.url_name) not in API_EXEMPT_ROUTES:
            raise ImproperlyConfigured(
                gettext("API without module: {value0}:{value1}").format(
                    value0=f"{match.namespace}", value1=f"{match.url_name}"
                )
            )
    return ()


def require_modules(request, *keys):
    """Check payload-dependent operations at the view boundary, before mutation."""
    if not availability_for_request(request).allows(keys):
        raise ModuleDisabled(gettext("This module has been disabled by the administrator."))
