"""Record search for the quick navigation palette.

Each provider reuses the list page's own visibility (the same querysets the lists use), is
offered only when the user may read that list and its module is enabled, and returns at most
a handful of matches.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext_lazy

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


def _tasks(user, query):
    from work.models import Task
    from work.permissions import task_queryset_for_user

    tasks = task_queryset_for_user(
        user, Task.objects.filter(structure_type="ACTIVITY").filter(title__icontains=query)
    ).order_by("-updated_at")[:RESULTS_PER_TYPE]
    # The third item flags tasks that mirror a source record (renewal, action plan...).
    return [
        (task.display_title, reverse("management:task-detail", args=[task.pk]), bool(task.source_type))
        for task in tasks
    ]


def _projects(user, query):
    from work.permissions import project_queryset_for_user

    projects = project_queryset_for_user(user, detail=True).filter(
        Q(code__icontains=query) | Q(title__icontains=query)
    )[:RESULTS_PER_TYPE]
    return [
        (f"{project.code} — {project.title}", reverse("management:project-detail", args=[project.pk]))
        for project in projects
    ]


def _contracts(user, query):
    from core.permissions import authorized_queryset
    from governance.models import Contract

    contracts = authorized_queryset(
        Contract.objects.select_related("supplier").filter(
            Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)
        ),
        user,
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

    suppliers = scoped_suppliers(user).filter(
        Q(legal_name__icontains=query) | Q(trade_name__icontains=query) | Q(tax_id__icontains=query)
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
        for appropriation in appropriations.order_by("-fiscal_year", "code")[:RESULTS_PER_TYPE]
    ]


def _risks(user, query):
    from governance.services.institutional_risks import visible_risks

    risks = visible_risks(user).filter(Q(code__icontains=query) | Q(title__icontains=query))[
        :RESULTS_PER_TYPE
    ]
    return [
        (f"{risk.code} — {risk.title}", reverse("management:risk-detail", args=[risk.pk])) for risk in risks
    ]


def _services(user, query):
    from core.permissions import authorized_queryset
    from governance.models import Service

    services = authorized_queryset(Service.objects.filter(name__icontains=query), user)[:RESULTS_PER_TYPE]
    return [(service.name, reverse("management:service-detail", args=[service.pk])) for service in services]


def _findings(user, query):
    from compliance.permissions import scoped_findings

    findings = scoped_findings(user).filter(Q(title__icontains=query) | Q(reference__icontains=query))[
        :RESULTS_PER_TYPE
    ]
    return [(finding.title, reverse("compliance:finding-detail", args=[finding.pk])) for finding in findings]


PROVIDERS = (
    SearchProvider("tasks", gettext_lazy("Tasks"), "tasks", ("management", "task-list"), _tasks),
    SearchProvider(
        "projects", gettext_lazy("Projects"), "projects", ("management", "project-list"), _projects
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
        "findings",
        gettext_lazy("Compliance findings"),
        "compliance-findings",
        ("compliance", "finding-list"),
        _findings,
    ),
)


def search_records(request, query: str) -> list[dict]:
    from core.module_access import availability_for_request, html_requirements
    from core.navigation import can_read_navigation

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
        for label, url, *mirror in provider.search(request.user, query):
            # Mirror tasks rank after the records they track, so the source comes first.
            (mirrors if any(mirror) else results).append(
                {"label": label, "url": url, "section": str(provider.section)}
            )
    return results + mirrors
