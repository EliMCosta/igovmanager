"""Record search for the quick navigation palette.

Each provider reuses the list page's own visibility (the same querysets the lists use), is
offered only when the user may read that list and its module is enabled, and returns at most
a handful of matches.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from urllib.parse import urlencode

from django.db.models import Case, F, IntegerField, Prefetch, Q, Value, When
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

SEARCH_MIN_LENGTH = 3
SEARCH_MAX_LENGTH = 100
RESULTS_PER_TYPE = 5


@dataclass(frozen=True)
class SearchProvider:
    key: str
    section: object
    read_key: str
    list_route: tuple[str, str]
    search: Callable


def _in_default_order(queryset):
    """The model's own order with the key as the tie-break: slicing it gives the same rows every time."""
    return queryset.order_by(*queryset.model._meta.ordering, "pk")


def _tasks(user, query):
    from work.models import Task
    from work.permissions import task_queryset_for_user

    tasks = task_queryset_for_user(
        user, Task.objects.filter(structure_type="ACTIVITY").filter(title__icontains=query)
    ).order_by("-updated_at", "pk")[:RESULTS_PER_TYPE]
    # The third item flags tasks that mirror a source record (renewal, action plan...).
    return [
        (task.display_title, reverse("management:task-detail", args=[task.pk]), bool(task.source_type))
        for task in tasks
    ]


def _projects(user, query):
    from work.permissions import project_queryset_for_user

    projects = _in_default_order(
        project_queryset_for_user(user, detail=True).filter(
            Q(code__icontains=query) | Q(title__icontains=query)
        )
    )[:RESULTS_PER_TYPE]
    return [
        (f"{project.code} — {project.title}", reverse("management:project-detail", args=[project.pk]))
        for project in projects
    ]


def _plans(user, query):
    from core.unit_scope import active_unit_scope
    from governance.models import ICTPlan, ICTPlanRevision
    from governance.services.planning_access import scoped_planning_cycles
    from governance.services.planning_workspace import cycle_url

    plans = ICTPlan.objects.filter(cycle__in=scoped_planning_cycles(user)).filter(
        Q(code__icontains=query)
        | Q(title__icontains=query)
        | Q(cycle__code__icontains=query)
        | Q(cycle__title__icontains=query)
    )
    scope = active_unit_scope(user)
    if scope is not None and scope.unit_ids is not None:
        plans = plans.exclude(Q(kind="TACTICAL") & ~Q(unit_id__in=scope.unit_ids))
    plans = (
        plans.select_related("cycle", "current_revision")
        .prefetch_related(
            Prefetch(
                "revisions",
                queryset=ICTPlanRevision.objects.filter(
                    state__in=["DRAFT", "RETURNED", "REVIEW", "APPRAISAL"]
                ).order_by("-revision"),
                to_attr="search_drafts",
            )
        )
        .order_by("code", "pk")[:RESULTS_PER_TYPE]
    )
    results = []
    for plan in plans:
        revisions = [r for r in [plan.current_revision, *plan.search_drafts[:1]] if r]
        if not revisions:
            results.append((f"{plan.code} — {plan.title}", cycle_url(plan.cycle, plan=plan)))
        for revision in revisions:
            label = f"{plan.code} — {plan.title} · {gettext('Revision')} {revision.revision} · {revision.get_state_display()}"
            results.append((label, cycle_url(plan.cycle, plan=plan, revision=revision)))
    return results


def _planning_demands(user, query):
    from governance.services.planning_access import visible_demands

    demands = (
        visible_demands(user)
        .filter(Q(title__icontains=query) | Q(description__icontains=query))
        .order_by("title", "pk")[:RESULTS_PER_TYPE]
    )
    return [
        (
            f"{demand.title} · {demand.get_state_display()}",
            reverse("management:planning-value-detail", args=["needs", demand.pk]),
        )
        for demand in demands
    ]


def _contracts(user, query):
    from core.permissions import authorized_queryset
    from governance.models import Contract

    contracts = authorized_queryset(
        Contract.objects.select_related("supplier").filter(
            Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)
        ),
        user,
    ).order_by(
        # The exact number first, then the open contracts, the latest term first, and a total order.
        Case(When(number__iexact=query, then=Value(0)), default=Value(1), output_field=IntegerField()),
        "-active",
        F("current_end_date").desc(nulls_last=True),
        "number",
        "year",
        "pk",
    )[:RESULTS_PER_TYPE]
    return [
        (
            f"{contract.display_number} — {contract.supplier.legal_name}",
            reverse("management:contract-detail", args=[contract.pk]),
        )
        for contract in contracts
    ]


def _suppliers(user, query):
    from governance.services.contracts import scoped_suppliers

    suppliers = _in_default_order(
        scoped_suppliers(user).filter(
            Q(legal_name__icontains=query) | Q(trade_name__icontains=query) | Q(tax_id__icontains=query)
        )
    )[:RESULTS_PER_TYPE]
    return [
        (supplier.legal_name, reverse("management:supplier-detail", args=[supplier.pk]))
        for supplier in suppliers
    ]


def _appropriations(user, query):
    from governance.services.finance import appropriations_for

    appropriations = appropriations_for(user).filter(Q(code__icontains=query) | Q(name__icontains=query))
    return [
        (str(appropriation), reverse("management:finance-appropriation-detail", args=[appropriation.pk]))
        for appropriation in appropriations.order_by("-fiscal_year", "code", "pk")[:RESULTS_PER_TYPE]
    ]


def _risks(user, query):
    from governance.services.institutional_risks import visible_risks

    risks = _in_default_order(
        visible_risks(user).filter(Q(code__icontains=query) | Q(title__icontains=query))
    )[:RESULTS_PER_TYPE]
    return [
        (f"{risk.code} — {risk.title}", reverse("management:risk-detail", args=[risk.pk])) for risk in risks
    ]


def _services(user, query):
    from core.permissions import authorized_queryset
    from governance.models import Service

    services = _in_default_order(authorized_queryset(Service.objects.filter(name__icontains=query), user))[
        :RESULTS_PER_TYPE
    ]
    return [(service.name, reverse("management:service-detail", args=[service.pk])) for service in services]


def _findings(user, query):
    from compliance.permissions import scoped_findings

    findings = (
        scoped_findings(user)
        .filter(Q(title__icontains=query) | Q(reference__icontains=query))
        .select_related("assessment__campaign", "assessment__program_control__control")
    )
    findings = _in_default_order(findings)[:RESULTS_PER_TYPE]
    return [
        (finding.display_title, reverse("compliance:finding-detail", args=[finding.pk]))
        for finding in findings
    ]


def _compliance_programs(user, query):
    from compliance.permissions import scoped_programs

    programs = scoped_programs(user).filter(Q(code__icontains=query) | Q(name__icontains=query))
    return [
        (f"{program.code} — {program.name}", reverse("compliance:program-detail", args=[program.pk]))
        for program in programs.order_by("code", "pk")[:RESULTS_PER_TYPE]
    ]


def _campaigns(user, query):
    from compliance.models import AssessmentCampaign
    from compliance.permissions import scoped_programs

    campaigns = AssessmentCampaign.objects.filter(program__in=scoped_programs(user)).filter(
        Q(name__icontains=query) | Q(program__code__icontains=query)
    )
    return [
        (
            f"{campaign.program.code} · {campaign.name}",
            reverse("compliance:campaign-detail", args=[campaign.pk]),
        )
        for campaign in campaigns.select_related("program").order_by("-starts_on", "pk")[:RESULTS_PER_TYPE]
    ]


def _external_audits(user, query):
    from compliance.permissions import scoped_external_audit_engagements

    engagements = _in_default_order(
        scoped_external_audit_engagements(user).filter(
            Q(reference__icontains=query) | Q(title__icontains=query) | Q(audit_firm__icontains=query)
        )
    )[:RESULTS_PER_TYPE]
    return [
        (
            f"{engagement.reference} — {engagement.title}",
            reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]),
        )
        for engagement in engagements
    ]


def _diligences(user, query):
    from compliance.permissions import scoped_external_audit_diligences

    diligences = _in_default_order(
        scoped_external_audit_diligences(user).filter(
            Q(reference__icontains=query) | Q(title__icontains=query)
        )
    )[:RESULTS_PER_TYPE]
    return [
        (
            f"{diligence.engagement.reference} · {diligence.reference} — {diligence.title}",
            reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]),
        )
        for diligence in diligences
    ]


def _grc_reports(user, query):
    from governance.models import GRCReport
    from governance.services.grc_reports import can_read_report

    reports = GRCReport.objects.filter(
        Q(recipients__icontains=query)
        | Q(unit__code__icontains=query)
        | Q(unit__name__icontains=query)
        | Q(program__name__icontains=query)
    )
    # Stream permission metadata rather than loading frozen report payloads. An arbitrary
    # pre-authorization limit can hide every readable match behind other units' drafts.
    reports = reports.only("kind", "unit_id", "state", "columns", "recipients", "period_end", "created_at")
    readable = (
        report
        for report in reports.order_by("-period_end", "-created_at", "pk").iterator(chunk_size=100)
        if can_read_report(user, report)
    )
    return [
        (
            f"{report.get_kind_display()} · {report.recipients}",
            reverse("management:grc-report-detail", args=[report.pk]),
        )
        for report in islice(readable, RESULTS_PER_TYPE)
    ]


def _scoped_catalog_search(user, query, model, fields, route):
    from core.permissions import scope_queryset

    condition = Q(pk__in=[])
    for field in fields:
        condition |= Q(**{f"{field}__icontains": query})
    rows = _in_default_order(scope_queryset(model.objects.filter(condition), user))[:RESULTS_PER_TYPE]
    return [(str(row), reverse(route, args=[row.pk])) for row in rows]


def _processes(user, query):
    from governance.models import ITProcess

    return _scoped_catalog_search(user, query, ITProcess, ("code", "name"), "management:process-detail")


def _changes(user, query):
    from governance.models import ChangeAssessment

    return _scoped_catalog_search(
        user, query, ChangeAssessment, ("external_reference", "title"), "management:change-detail"
    )


def _continuity(user, query):
    from governance.models import ContinuityPlan

    return _scoped_catalog_search(
        user, query, ContinuityPlan, ("code", "title"), "management:continuity-detail"
    )


def _indicators(user, query):
    from governance.models import PerformanceIndicator

    return _scoped_catalog_search(
        user, query, PerformanceIndicator, ("code", "name"), "management:indicator-detail"
    )


def _architecture(user, query):
    from governance.models import ArchitectureElement
    from governance.services.architecture import visible

    rows = visible(user, ArchitectureElement).filter(Q(code__icontains=query) | Q(title__icontains=query))
    return [
        (f"{row.code} — {row.title}", reverse("management:architecture-detail", args=["elements", row.pk]))
        for row in _in_default_order(rows)[:RESULTS_PER_TYPE]
    ]


def _releases(user, query):
    from governance.release_api import scoped
    from governance.release_models import Release

    rows = scoped(user, Release).filter(Q(code__icontains=query) | Q(title__icontains=query))
    return [
        (str(row), reverse("management:release-detail", args=[row.pk]))
        for row in _in_default_order(rows)[:RESULTS_PER_TYPE]
    ]


def _decisions(user, query):
    from core.permissions import scope_queryset
    from governance.models import GovernanceDecision

    rows = scope_queryset(
        GovernanceDecision.objects.filter(Q(reference__icontains=query) | Q(title__icontains=query)),
        user,
    )
    return [
        (
            f"{row.reference} — {row.title}" if row.reference else row.title,
            reverse("management:decision-detail", args=[row.pk]),
        )
        for row in _in_default_order(rows)[:RESULTS_PER_TYPE]
    ]


def _guiding_documents(user, query):
    from governance.models import GuidingDocument
    from governance.services.scoped_records import scoped_governance_records

    rows = scoped_governance_records(
        GuidingDocument.objects.select_related("current_revision").filter(
            Q(code__icontains=query) | Q(current_revision__title__icontains=query)
        ),
        user,
    )
    return [
        (str(row), reverse("management:guiding-document-detail", args=[row.pk]))
        for row in _in_default_order(rows)[:RESULTS_PER_TYPE]
    ]


def _products(user, query):
    from governance.models import Product

    return _scoped_catalog_search(user, query, Product, ("name",), "management:product-detail")


def _applications(user, query):
    from governance.models import Application

    return _scoped_catalog_search(user, query, Application, ("name",), "management:application-detail")


def _configuration_items(user, query):
    from governance.models import ConfigurationItem

    return _scoped_catalog_search(
        user, query, ConfigurationItem, ("name",), "management:configuration-item-detail"
    )


def _risk_policies(user, query):
    from governance.models import RiskPolicy

    policies = RiskPolicy.objects.filter(Q(semver__icontains=query) | Q(notes__icontains=query))
    # Policies have no page of their own: the register opens filtered to the version.
    url = reverse("management:risk-policy-list")
    return [
        (
            gettext("Risk policy {value0} — {value1}").format(
                value0=policy.semver, value1=policy.get_state_display()
            ),
            f"{url}?{urlencode({'q': policy.semver})}",
        )
        for policy in policies.order_by("-version")[:RESULTS_PER_TYPE]
    ]


PROVIDERS = (
    SearchProvider(
        "processes", gettext_lazy("Processes"), "processes", ("management", "process-list"), _processes
    ),
    SearchProvider("changes", gettext_lazy("Changes"), "changes", ("management", "change-list"), _changes),
    SearchProvider(
        "continuity",
        gettext_lazy("Continuity plans"),
        "continuity",
        ("management", "continuity-list"),
        _continuity,
    ),
    SearchProvider(
        "indicators", gettext_lazy("Indicators"), "indicators", ("management", "indicator-list"), _indicators
    ),
    SearchProvider(
        "architecture",
        gettext_lazy("Architecture"),
        "architecture",
        ("management", "architecture"),
        _architecture,
    ),
    SearchProvider(
        "releases", gettext_lazy("Releases"), "releases", ("management", "release-list"), _releases
    ),
    SearchProvider(
        "decisions",
        gettext_lazy("Decisions and supervision"),
        "decisions",
        ("management", "decision-list"),
        _decisions,
    ),
    SearchProvider(
        "guiding-documents",
        gettext_lazy("Guiding documents"),
        "guiding_documents",
        ("management", "guiding-document-list"),
        _guiding_documents,
    ),
    SearchProvider("tasks", gettext_lazy("Tasks"), "tasks", ("management", "task-list"), _tasks),
    SearchProvider(
        "projects", gettext_lazy("Projects"), "projects", ("management", "project-list"), _projects
    ),
    SearchProvider("plans", gettext_lazy("IT planning"), "planning", ("management", "planning-list"), _plans),
    SearchProvider(
        "planning-demands",
        gettext_lazy("Demands and value"),
        "planning-value",
        ("management", "planning-value-list"),
        _planning_demands,
    ),
    SearchProvider(
        "contracts", gettext_lazy("Contracts"), "contracts", ("management", "contract-list"), _contracts
    ),
    SearchProvider(
        "suppliers", gettext_lazy("Suppliers"), "suppliers", ("management", "supplier-list"), _suppliers
    ),
    SearchProvider(
        "appropriations",
        gettext_lazy("Budget appropriations"),
        "finance",
        ("management", "finance-appropriation-list"),
        _appropriations,
    ),
    SearchProvider("risks", gettext_lazy("Risks"), "risks", ("management", "risk-list"), _risks),
    SearchProvider(
        "services", gettext_lazy("Services"), "services", ("management", "service-list"), _services
    ),
    SearchProvider(
        "products", gettext_lazy("Products"), "products", ("management", "product-list"), _products
    ),
    SearchProvider(
        "applications",
        gettext_lazy("Applications"),
        "applications",
        ("management", "application-list"),
        _applications,
    ),
    SearchProvider(
        "configuration-items",
        gettext_lazy("Configuration items"),
        "configuration-items",
        ("management", "configuration-item-list"),
        _configuration_items,
    ),
    SearchProvider(
        "findings",
        gettext_lazy("Compliance findings"),
        "compliance-findings",
        ("compliance", "finding-list"),
        _findings,
    ),
    SearchProvider(
        "compliance-programs",
        gettext_lazy("Compliance programs"),
        "compliance-programs",
        ("compliance", "program-list"),
        _compliance_programs,
    ),
    SearchProvider(
        "campaigns",
        gettext_lazy("Campaigns"),
        "compliance-campaigns",
        ("compliance", "campaign-list"),
        _campaigns,
    ),
    SearchProvider(
        "external-audits",
        gettext_lazy("External audits"),
        "compliance-external-audits",
        ("compliance", "external-audit-engagement-list"),
        _external_audits,
    ),
    SearchProvider(
        "diligences",
        gettext_lazy("Audit requests"),
        "compliance-external-audits",
        ("compliance", "external-audit-engagement-list"),
        _diligences,
    ),
    SearchProvider(
        "grc-reports",
        gettext_lazy("Periodic reports"),
        "risk-reports",
        ("management", "grc-report-list"),
        _grc_reports,
    ),
    SearchProvider(
        "risk-policies",
        gettext_lazy("Risk policies"),
        "risk-policies",
        ("management", "risk-policy-list"),
        _risk_policies,
    ),
)


def search_records(request, query: str) -> list[dict]:
    from core.permissions import read_capability_snapshot, unit_tree_scope

    with read_capability_snapshot(request.user), unit_tree_scope():
        return _search_records(request, query)


def _search_records(request, query: str) -> list[dict]:
    from core.module_access import availability_for_request, html_requirements
    from core.navigation import ITEMS, SECTION_ICONS, can_read_navigation

    query = query.strip()
    if len(query) < SEARCH_MIN_LENGTH or len(query) > SEARCH_MAX_LENGTH:
        return []
    availability = availability_for_request(request)
    results, mirrors = [], []
    for provider in PROVIDERS:
        if not can_read_navigation(request.user, provider.read_key):
            continue
        if not availability.allows(html_requirements(*provider.list_route)):
            continue
        # Each record shows the icon of the menu entry that lists it.
        icon_key = {
            "planning-value": "planning",
            "planning-objectives": "planning",
            "risk-catalogs": "risks",
            "risk-program": "risks",
            "risk-reports": "risks",
            "risk-policies": "risks",
            "contract-reviews": "contracts",
            "publication-sources": "publications",
        }.get(provider.read_key, provider.read_key)
        item = ITEMS.get(icon_key)
        icon = (item.icon or SECTION_ICONS.get(item.section, "")) if item else ""
        for label, url, *mirror in provider.search(request.user, query):
            # Mirror tasks rank after the records they track, so the source comes first.
            (mirrors if any(mirror) else results).append(
                {"label": label, "url": url, "section": str(provider.section), "icon": icon}
            )
    return results + mirrors
