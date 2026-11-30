"""Organizational analysis is a presentation filter, never an authorization grant."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db.models import Q, QuerySet
from django.http import QueryDict
from django.urls import Resolver404, resolve, reverse
from django.utils.translation import gettext

from .models import OrganizationUnit, Role, RoleAssignment
from .permissions import (
    DIRECTION_MODELS,
    MANAGEMENT_UNIT_SCOPE_ATTR,
    UnitTree,
    is_configuration_capability,
    unit_tree,
)

MANAGEMENT_UNIT_SCOPE_SESSION_KEY = "management_unit_scope"
SCOPE_MODE_SESSION_KEY = "management_unit_scope_mode"
SCOPE_PARAMETERS = ("scope_unit", "scope_mode", "scope_content")
# Compliance reports left Data › Exports for the compliance area and keep its scope exemption.
UNIT_SCOPE_EXEMPT_ITEMS = frozenset(
    {
        "pages",
        "imports",
        "jobs",
        "audit",
        "notifications",
        "exports",
        "compliance-reports",
        "operation-overview",
    }
)
UNIT_SCOPE_EXEMPT_ROUTES = frozenset(
    {
        ("management", "risk-policy-list"),
        ("management", "grc-report-list"),
        ("management", "process-reference-list"),
        ("management", "scf-reference-list"),
        ("management", "scf-reference-kind-list"),
        ("management", "task-template-list"),
        ("management", "project-template-list"),
        ("management", "process-connector-list"),
        ("management", "acquisition-catalog-list"),
        ("management", "help"),
        ("compliance", "catalog-list"),
        ("compliance", "catalog-translation-list"),
    }
)
PERSONAL_TASK_TABS = frozenset({"mine", "following"})

PERSONAL_ROUTES = frozenset(
    {
        "notification-list",
        "notification-read",
        "notification-open",
        "notification-read-all",
        "notification-settings",
        "my-access",
        "my-mcp-keys",
        "mcp-oauth-authorize",
    }
)
NON_CANONICAL_COLLECTION_ROUTES = frozenset(
    {
        "architecture-graph",
        "architecture-export",
        "finance-export-appropriations",
        "finance-export-projection",
    }
)
INSTITUTIONAL_MODELS = DIRECTION_MODELS | {"compliance.complianceprogram"}
# Only resources with explicit shared semantics belong here. NULL alone is not institutional.
PARTITION_ROUTES = {
    # The compliance dashboard: its posture splits like the programs it counts.
    "dashboard": "compliance.complianceprogram",
    # The GRC overview embeds that dashboard and must count the same programs.
    "grc-overview": "compliance.complianceprogram",
    "program-list": "compliance.complianceprogram",
    "assessment-list": "compliance.controlassessment",
    "finding-list": "compliance.compliancefinding",
    "evidence-list": "compliance.evidenceartifact",
    "external-audit-engagement-list": "compliance.externalauditengagement",
    "external-report-list": "compliance.externalauditreport",
    "campaign-list": "compliance.assessmentcampaign",
    "effective-control-list": "compliance.programcontrol",
    "tracking-list": None,
    "awaiting-decision-list": None,
    "guiding-document-list": "governance.guidingdocument",
    "indicator-list": "governance.performanceindicator",
    "organization": "governance.governancebody",
    "supplier-list": "governance.supplier",
    "publication-list": "governance.publication",
    "publication-source-list": None,
    "release-versions": "governance.itemversion",
}
_current_request = ContextVar("analysis_request", default=None)
_scope_override = ContextVar("analysis_scope_override", default=None)


@dataclass(frozen=True)
class UnitScope:
    unit_ids: frozenset[str] | None
    includes_institutional: bool = False
    mode: str = "subtree"
    content: str = "local"
    unit_id: str = "all"

    def query(self, field: str = "unit_id", *, institutional: bool = False) -> Q:
        if self.content == "institutional":
            return Q(**{f"{field}__isnull": True}) if institutional else Q(pk__in=[])
        query = Q() if self.unit_ids is None else Q(**{f"{field}__in": self.unit_ids})
        if self.includes_institutional or (institutional and self.content == "all"):
            # Q() | Q(...) collapses to the right-hand side, so unrestricted must stay Q().
            return query if self.unit_ids is None else query | Q(**{f"{field}__isnull": True})
        if institutional:
            query &= Q(**{f"{field}__isnull": False})
        return query

    def contains(self, unit_id) -> bool:
        if not unit_id:
            return self.includes_institutional or self.unit_ids is None
        return self.unit_ids is None or str(unit_id) in self.unit_ids

    def parameters(self) -> dict[str, str]:
        return {"scope_unit": self.unit_id, "scope_mode": self.mode, "scope_content": self.content}


def resolve_unit_scope(unit: OrganizationUnit, mode: str | None = None) -> UnitScope:
    request = _current_request.get()
    current = _scope_override.get() or getattr(request, "analysis_scope", None)
    if current is not None and current.unit_id == str(unit.pk) and mode is None:
        return current
    mode = mode or "subtree"
    cache = getattr(unit, "_resolved_management_scopes", {})
    if mode not in cache:
        ids = {str(unit.pk)} if mode == "own" else unit_tree().descendant_ids([unit.pk])
        cache[mode] = UnitScope(frozenset(ids), mode=mode, unit_id=str(unit.pk))
        unit._resolved_management_scopes = cache
    return cache[mode]


def unit_scope_query(unit: OrganizationUnit | None, field: str = "unit_id") -> Q:
    return resolve_unit_scope(unit).query(field) if unit is not None else Q()


def active_unit_scope(user) -> UnitScope | None:
    if hasattr(user, "_analysis_enabled"):
        return (
            (_scope_override.get() or getattr(user, "_analysis_scope", None))
            if user._analysis_enabled
            else None
        )
    # Explicit service/test callers can still bind a unit without an HTTP request.
    unit = getattr(user, "_management_unit_scope", None)
    return resolve_unit_scope(unit) if unit is not None else None


@contextmanager
def analysis_request(request):
    token = _current_request.set(request)
    try:
        yield
    finally:
        _current_request.reset(token)


@contextmanager
def analysis_content(content):
    request = _current_request.get()
    scope = _scope_override.get() or getattr(request, "analysis_scope", None)
    token = _scope_override.set(replace(scope, content=content) if scope else None)
    try:
        yield
    finally:
        _scope_override.reset(token)


@contextmanager
def authorization_only(user):
    enabled = getattr(user, "_analysis_enabled", None)
    user._analysis_enabled = False
    try:
        yield
    finally:
        if enabled is None:
            del user._analysis_enabled
        else:
            user._analysis_enabled = enabled


def _data_roots(rows) -> set[str] | None:
    roots = set()
    for role_id, unit_id, code in rows:
        if code and role_id != Role.ADMIN and not is_configuration_capability(code):
            if unit_id is None:
                return None
            roots.add(str(unit_id))
    return roots


def available_management_units(user) -> QuerySet:
    if not user.is_authenticated:
        return OrganizationUnit.objects.none()
    roots = _data_roots(
        RoleAssignment.objects.filter(user=user, role__active=True).values_list(
            "role_id", "unit_id", "role__capabilities__code"
        )
    )
    queryset = OrganizationUnit.objects.all()
    return queryset if roots is None else queryset.filter(pk__in=unit_tree().descendant_ids(roots))


selectable_management_units = available_management_units


@dataclass(frozen=True)
class UnitOption:
    pk: str
    label: str
    active: bool = True
    has_children: bool = False


def management_unit_options(rows, selected: OrganizationUnit | None = None, *, include_inactive=False):
    roots = _data_roots(rows)
    if roots == set():
        return []
    units = list(OrganizationUnit.objects.values_list("pk", "parent_id", "code", "name", "active"))
    tree = UnitTree((pk, parent_id) for pk, parent_id, *_ in units)
    reachable = {str(row[0]) for row in units} if roots is None else tree.descendant_ids(roots)
    labels = {str(pk): (f"{code} — {name}", active) for pk, _, code, name, active in units}
    tops = [
        str(pk) for pk, parent_id, *_ in units if str(pk) in reachable and str(parent_id) not in reachable
    ]
    selected_id = str(selected.pk) if selected else ""
    options, pending = [], [(pk, 0) for pk in reversed(tops)]
    while pending:
        pk, depth = pending.pop()
        label, active = labels[pk]
        shown = active or include_inactive or pk == selected_id
        if shown:
            indent = "\u00a0\u00a0" * depth + ("↳ " if depth else "")
            options.append(UnitOption(pk, indent + label, active, bool(tree.children.get(pk))))
        pending.extend(
            (child, depth + int(shown)) for child in reversed(tree.children.get(pk, ())) if child in reachable
        )
    return options


def unit_scope_exempt(request, navigation) -> bool:
    match = getattr(request, "resolver_match", None)
    return (
        navigation.get("section") == "settings"
        or navigation.get("item") in UNIT_SCOPE_EXEMPT_ITEMS
        or (match is not None and (match.namespace, match.url_name) in UNIT_SCOPE_EXEMPT_ROUTES)
    )


def personal_task_tab(parameters):
    tab = parameters.get("tab", "mine").strip()
    if "tab" not in parameters and parameters.get("group", "").strip() == "follow":
        tab = "following"
    return tab if tab in {"mine", "following", "managed", "pools", "operation"} else "mine"


def partition_key(match):
    if match is None:
        return ""
    if match.url_name == "release-workspace" and match.kwargs.get("kind") == "versions":
        return "release-versions"
    return match.url_name


def page_policy(request, match) -> str:
    if request.path.startswith("/api/"):
        actions = getattr(match.func, "actions", {})
        return (
            "collection"
            if request.method in {"GET", "HEAD"}
            and actions.get("get")
            in {"list", "gantt", "matrix", "coverage", "totals", "summary", "health", "outcomes", "export"}
            else "object"
        )
    if match.url_name == "task-list" and personal_task_tab(request.GET) in PERSONAL_TASK_TABS:
        return "personal"
    if match.url_name in PERSONAL_ROUTES:
        return "personal"
    from .navigation import ITEMS, ROUTES

    owner = ROUTES.get((match.namespace, match.url_name))
    item = ITEMS.get(owner.item) if owner else None
    if (item and (item.section == "settings" or item.key in UNIT_SCOPE_EXEMPT_ITEMS)) or (
        match.namespace,
        match.url_name,
    ) in UNIT_SCOPE_EXEMPT_ROUTES:
        return "global"
    if request.method not in {"GET", "HEAD"}:
        return "object"
    if any(key in match.kwargs for key in ("pk", "project_pk", "task_pk", "cycle_pk", "revision_pk")):
        return "object"
    name = match.url_name or ""
    if name.endswith(("-list", "-overview", "-matrix", "-board")) or name in {
        "service-management",
        "topology",
        "process-monitoring",
        "process-monitoring-detail",
        "planning-list",
        "organization",
        "release-workspace",
        "dashboard",
        "finance",
        "finance-accrual",
        "finance-cash",
        "finance-carryover",
        "finance-export-appropriations",
        "finance-export-projection",
        "architecture",
        "architecture-matrices",
        "architecture-graph",
        "architecture-export",
        "acquisition-items",
        "risk-program",
    }:
        return "collection"
    return "object"


def parse_scope(user, parameters, default_content="local") -> tuple[UnitScope, OrganizationUnit | None]:
    raw = parameters.get("scope_unit", "all") or "all"
    mode = parameters.get("scope_mode", "subtree")
    content = parameters.get("scope_content", default_content)
    if mode not in {"own", "subtree"} or content not in {"all", "local", "institutional"}:
        raise ValidationError(gettext("Invalid analysis scope."))
    if raw == "all":
        return UnitScope(None, mode="subtree", content=content), None
    try:
        pk = UUID(raw)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError(gettext("Invalid analysis scope.")) from exc
    unit = available_management_units(user).filter(pk=pk).first()
    if unit is None:
        raise ValidationError(gettext("Invalid analysis scope."))
    ids = {str(unit.pk)} if mode == "own" else unit_tree().descendant_ids([unit.pk])
    return UnitScope(frozenset(ids), mode=mode, content=content, unit_id=str(unit.pk)), unit


def parse_personal_task_scope(user, parameters) -> UnitScope:
    return parse_scope(
        user,
        {
            "scope_unit": parameters.get("personal_unit", "all"),
            "scope_mode": parameters.get("personal_mode", "subtree"),
        },
    )[0]


def bind_management_unit_scope(request) -> None:
    request.management_unit_scope = None
    request.analysis_scope = None
    request.analysis_policy = "global"
    request.analysis_collections = {}
    request.user._management_unit_scope = None
    request.user._analysis_enabled = False
    request.user._analysis_scope = None
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, "")
    if not request.user.is_authenticated:
        return
    try:
        match = getattr(request, "resolver_match", None) or resolve(request.path_info)
    except Resolver404:
        # An unknown /manage/ address still renders in the management shell (core.views.error_404), so its
        # scope control shows the session scope as the management index would.
        if not request.path_info.startswith(reverse("management:index")):
            return
        match = resolve(reverse("management:index"))
    api = request.path.startswith("/api/")
    if not api and match.namespace not in {"management", "compliance"}:
        return
    request.analysis_policy = page_policy(request, match)
    explicit = any(key in request.GET for key in SCOPE_PARAMETERS)
    if api and not explicit:
        return
    parameters = request.GET
    if not explicit and not api:
        parameters = {
            "scope_unit": request.session.get(MANAGEMENT_UNIT_SCOPE_SESSION_KEY) or "all",
            "scope_mode": request.session.get(SCOPE_MODE_SESSION_KEY, "subtree"),
        }
    # Partitioned collections show units and organizational records together unless filtered.
    default_content = "all" if partition_key(match) in PARTITION_ROUTES else "local"
    try:
        scope, unit = parse_scope(request.user, parameters, default_content)
    except ValidationError:
        if explicit:
            request.analysis_error = True
            return
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)
        request.session.pop(SCOPE_MODE_SESSION_KEY, None)
        request.analysis_preference_reset = True
        scope, unit = UnitScope(None, content=default_content), None
    request.analysis_scope = scope
    request.management_unit_scope = unit
    request.user._management_unit_scope = unit
    request.user._analysis_scope = scope
    request.user._analysis_enabled = request.analysis_policy == "collection"
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, str(unit.pk) if unit else "")
    request.analysis_canonicalize = (
        not api
        and not explicit
        and request.analysis_policy == "collection"
        and match.url_name not in NON_CANONICAL_COLLECTION_ROUTES
    )


def scope_url(request, url, *, scope=None, reset=False):
    from .navigation import compatible_scope_filter

    if not request or not url:
        return url
    scope = scope or getattr(request, "analysis_scope", None)
    if scope is None:
        return url
    parts = urlsplit(str(url))
    if (
        parts.scheme
        or parts.netloc
        or (not parts.path and not parts.query)
        or (parts.path and not parts.path.startswith(reverse("management:index")))
    ):
        return url
    query = QueryDict(parts.query, mutable=True)
    if reset:
        for key in list(query):
            if key.startswith("page") or key in {"scope_content", "scope_inactive"}:
                query.pop(key)
            elif key in {
                "unit",
                "project",
                "contract",
                "program",
                "portfolio",
            } and not compatible_scope_filter(request, parts.path, key, query.getlist(key), scope):
                query.pop(key)
    for key, value in scope.parameters().items():
        if key == "scope_content" and parts.path and parts.path != request.path:
            # The coverage filter belongs to the list it was chosen on.
            try:
                target_name = partition_key(resolve(parts.path))
            except Resolver404:
                target_name = ""
            value = "all" if target_name in PARTITION_ROUTES else "local"
        if reset or key not in query:
            query[key] = value
    return urlunsplit(("", "", parts.path, query.urlencode(), parts.fragment))


def institutional_field(model, field):
    label = model._meta.label_lower
    if label in INSTITUTIONAL_MODELS:
        return True
    current = model
    for name in field.split("__")[:-1]:
        try:
            current = current._meta.get_field(name).related_model
        except (FieldDoesNotExist, AttributeError):
            return False
        if current is None:
            return False
    return current._meta.label_lower in INSTITUTIONAL_MODELS


def apply_analysis_scope(queryset, scope, field="unit_id", *, remember=True):
    if scope is None:
        return queryset
    institutional = institutional_field(queryset.model, field)
    request = _current_request.get()
    if remember and request is not None and institutional:
        request.analysis_collections.setdefault(queryset.model._meta.label_lower, (queryset, field, "unit"))
    return queryset.filter(scope.query(field, institutional=institutional))


def remember_collection(queryset, field, kind):
    request = _current_request.get()
    if request is not None:
        request.analysis_collections.setdefault(queryset.model._meta.label_lower, (queryset, field, kind))


def scope_label(request):
    scope = getattr(request, "analysis_scope", None)
    unit = getattr(request, "management_unit_scope", None)
    if not scope or not unit:
        return gettext("All units in my scope")
    return (
        gettext("{unit} and subordinate units").format(unit=unit.code)
        if scope.mode == "subtree" and scope.unit_ids and len(scope.unit_ids) > 1
        else gettext("{unit} only").format(unit=unit.code)
    )


def partition_query(scope, field, kind, content):
    narrowed = replace(scope, content=content)
    if kind == "supplier":
        return (
            Q() if content != "local" or scope.unit_ids is None else Q(contracts__unit_id__in=scope.unit_ids)
        )
    if kind == "publication":
        return Q(pk__in=field[content])
    return narrowed.query(field, institutional=True)


def coverage_filter_shown(request) -> bool:
    """Partitioned collections offer the coverage filter (all, units or organizational) in their filters."""
    match = getattr(request, "resolver_match", None)
    return (
        partition_key(match) in PARTITION_ROUTES and getattr(request, "analysis_policy", "") == "collection"
    )


def analysis_context(request, assignment_rows=None):
    scope = getattr(request, "analysis_scope", None)
    if scope is None:
        return {}
    match = getattr(request, "resolver_match", None)
    key = partition_key(match)
    label = PARTITION_ROUTES.get(key)
    collection = getattr(request, "analysis_collections", {}).get(label)
    coverage, coverage_all_url = [], ""
    if coverage_filter_shown(request):
        queryset, field, kind = collection if collection else (None, None, "unit")
        options = (
            (("all", gettext("Shared catalog")), ("local", gettext("With contracts in the scope")))
            if kind == "supplier"
            else (
                ("all", gettext("Units and organizational")),
                ("local", gettext("Units only")),
                ("institutional", gettext("Organizational only")),
            )
        )
        extra = getattr(request, "analysis_extra_counts", {})
        sources = getattr(request, "analysis_count_sources", None)
        for content, title in options:
            count = None
            if queryset is not None:
                count = queryset.filter(partition_query(scope, field, kind, content)).distinct().count()
                count += sum(extra.values()) if content == "all" else extra.get(content, 0)
            elif extra:
                count = sum(extra.values()) if content == "all" else extra.get(content, 0)
            if sources:
                count = sum(
                    query.filter(replace(scope, content=content).query(unit_field, institutional=True))
                    .distinct()
                    .count()
                    for query, unit_field in sources
                )
            coverage.append({"value": content, "label": title, "count": count})
        params = request.GET.copy()
        for key in [key for key in params if key.startswith("page")]:
            params.pop(key)
        params["scope_content"] = "all"
        coverage_all_url = request.path + "?" + params.urlencode()
    no_access = False
    if scope.unit_ids is not None and request.analysis_policy == "collection" and match:
        from core.navigation import READ_RULES, ROUTES
        from core.permissions import CapabilityGrants

        owner = ROUTES.get((match.namespace, match.url_name))
        rule = READ_RULES.get(owner.local_item or owner.item) if owner else None
        if rule:
            grants = CapabilityGrants(request.user, rows=assignment_rows)
            no_access = not any(
                (allowed is None or (not global_only and bool(allowed & scope.unit_ids)))
                for capability, action, global_only in rule
                for allowed in [grants.units(capability, action)]
            )
    # Empty lists offer to widen a narrowed scope (same page, every unit in the user's scope).
    widen_url = ""
    if scope.unit_id != "all" and request.analysis_policy == "collection":
        params = request.GET.copy()
        for key in [key for key in params if key.startswith("page")]:
            params.pop(key)
        for key, value in replace(scope, unit_id="all", mode="subtree").parameters().items():
            params[key] = value
        widen_url = request.path + "?" + params.urlencode()
    return {
        "scope": scope,
        "label": scope_label(request),
        "widen_url": widen_url,
        "policy": request.analysis_policy,
        "coverage": coverage,
        "coverage_all_url": coverage_all_url,
        "coverage_label": next((o["label"] for o in coverage if o["value"] == scope.content), ""),
        "no_access": no_access,
        "inactive": request.GET.get("scope_inactive") == "1",
    }


def collection_scope(selected_unit=None):
    request = _current_request.get()
    if request is not None:
        return active_unit_scope(request.user)
    return resolve_unit_scope(selected_unit) if selected_unit is not None else None


def suggest_analysis_unit(form, user):
    """Suggest only from an already action-authorized field; never overwrite input."""
    from core.permissions import active_unit_scope_id

    instance = getattr(form, "instance", None)
    if (
        form.is_bound
        or (instance is not None and not instance._state.adding)
        or "unit" not in form.fields
        or form.initial.get("unit")
    ):
        return
    pk = active_unit_scope_id(user)
    if pk and form.fields["unit"].queryset.filter(pk=pk, active=True).exists():
        form.initial["unit"] = pk
