"""Exportable lists beyond contracts: tasks, risks and compliance findings.

Each resource says who may export it, which rows the requester may export right now, and
how a row becomes columns. Generation and download both call ``records()``, so a file is
only handed over while every exported row is still within the downloader's export scope.
Contracts keep their own path in ``exports.py`` (analysis-scope snapshots, unit manifest).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from django.db.models import Case, QuerySet, Value, When
from django.utils.translation import gettext, gettext_lazy

from core.localization import format_date, money_label, money_number
from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    apply_active_unit_scope,
    authorized_queryset,
    has_action_capability,
)


@dataclass(frozen=True)
class ExportResource:
    key: str
    label: object
    filename: str
    headers: tuple
    can_export: Callable
    records: Callable[..., QuerySet]
    rows: Callable[[list], Iterable[list]]
    filter_keys: frozenset = frozenset()


def _filters(parameters) -> dict:
    from core.list_filters import query_params

    return query_params((parameters or {}).get("filters", {}))


# Tasks -------------------------------------------------------------------------------------


def _can_export_tasks(user) -> bool:
    return has_action_capability(user, CapabilityCode.TASKS_MANAGE, "export")


def _task_records(user, parameters=None) -> QuerySet:
    from work.models import Task
    from work.permissions import task_queryset_for_user

    # The task list's analysis scope (bound from the export's snapshot), as on the page.
    queryset = apply_active_unit_scope(
        task_queryset_for_user(user, Task.objects.filter(structure_type="ACTIVITY")), user
    )
    queryset = authorized_queryset(
        queryset, user, roles=action_capability_candidates(CapabilityCode.TASKS_MANAGE, "export")
    )
    filters = _filters(parameters)
    from work.models import TaskOrigin
    from work.task_filters import filter_tasks

    if "tab" in filters:
        tab = filters.get("tab")
        if tab == "mine":
            queryset = queryset.filter(assignee=user).exclude(origin=TaskOrigin.OPERATION)
        elif tab == "following":
            queryset = queryset.filter(followers__user=user).exclude(origin=TaskOrigin.OPERATION)
        elif tab == "pools":
            queryset = task_queryset_for_user(
                user,
                queryset.filter(assignee__isnull=True).exclude(origin=TaskOrigin.OPERATION),
                claimable_only=True,
            )
        elif tab == "managed":
            queryset = task_queryset_for_user(
                user, queryset.exclude(origin=TaskOrigin.OPERATION), managed_only=True
            )
        elif tab == "operation":
            queryset = queryset.filter(origin=TaskOrigin.OPERATION)
    if filters.get("tab") in {"mine", "following"} and any(
        key in filters for key in ("personal_unit", "personal_mode")
    ):
        from core.unit_scope import apply_analysis_scope, parse_scope

        personal_scope, _ = parse_scope(
            user,
            {
                "scope_unit": filters.get("personal_unit", "all"),
                "scope_mode": filters.get("personal_mode", "subtree"),
            },
        )
        queryset = apply_analysis_scope(queryset, personal_scope)
    queryset, _selected = filter_tasks(
        queryset, filters, user, board_view=filters.get("view", "kanban") == "kanban"
    )
    return (
        queryset.select_related("project", "unit", "assignee", "required_role", "required_capability")
        .distinct()
        .order_by("due_date", "title", "pk")
    )


def _task_rows(tasks):
    for task in tasks:
        if task.assignee_id:
            owner = task.assignee.get_full_name() or task.assignee.get_username()
        elif task.required_role_id:
            owner = task.required_role.display_name
        elif task.required_capability_id:
            owner = task.required_capability.display_name
        else:
            owner = ""
        yield [
            task.title,
            task.project.code if task.project_id else "",
            task.unit.code if task.unit_id else "",
            str(owner),
            task.get_status_display(),
            task.get_priority_display(),
            format_date(task.start_date),
            format_date(task.due_date),
            format_date(task.deadline),
            task.domain_label or task.get_origin_display(),
        ]


# Risks -------------------------------------------------------------------------------------


# The third line exports the register it audits (read-only) with its assurance export.
RISK_EXPORT_CAPABILITIES = (CapabilityCode.GOVERNANCE_MANAGE, CapabilityCode.COMPLIANCE_ASSURANCE_READ)


def _can_export_risks(user) -> bool:
    return any(has_action_capability(user, capability, "export") for capability in RISK_EXPORT_CAPABILITIES)


def _risk_records(user, parameters=None) -> QuerySet:
    from governance.services.institutional_risks import filter_risks, visible_risks

    queryset = authorized_queryset(
        visible_risks(user),
        user,
        roles=[
            candidate
            for capability in RISK_EXPORT_CAPABILITIES
            for candidate in action_capability_candidates(capability, "export")
        ],
    )
    queryset, _applied = filter_risks(queryset, _filters(parameters), user)
    return queryset.select_related("unit", "owner", "category").order_by("code", "pk")


def _risk_rows(risks):
    for risk in risks:
        yield [
            risk.code,
            risk.title,
            risk.unit.code if risk.unit_id else "",
            str(risk.category) if risk.category_id else "",
            (risk.owner.get_full_name() or risk.owner.get_username()) if risk.owner_id else "",
            risk.inherent_score,
            risk.residual_score,
            risk.get_response_display(),
            risk.get_status_display(),
            format_date(risk.due_date),
            format_date(risk.next_review),
        ]


# Compliance findings -----------------------------------------------------------------------


def _finding_capability(user) -> str:
    from compliance.permissions import _read_capability

    return _read_capability(user)


def _can_export_findings(user) -> bool:
    return has_action_capability(user, _finding_capability(user), "export")


def _finding_records(user, parameters=None) -> QuerySet:
    from compliance.models import FindingSeverity
    from compliance.permissions import scoped_findings
    from core.list_filters import filter_values

    queryset = authorized_queryset(
        scoped_findings(user),
        user,
        field="program__unit_id",
        roles=action_capability_candidates(_finding_capability(user), "export"),
    )
    from compliance.lifecycle import archive_filter
    from compliance.services.findings import finding_search_q

    filters = _filters(parameters)
    if "program_archived" in filters:
        queryset = archive_filter(queryset, filters)
    if query := filters.get("q", "").strip():
        queryset = queryset.filter(finding_search_q(query))
    if severities := filter_values(filters, "severity", allowed=FindingSeverity.values):
        queryset = queryset.filter(severity__in=severities)
    origins = filter_values(filters, "origin", allowed=("internal", "external"))
    if origins == ["internal"]:
        queryset = queryset.filter(assessment__isnull=False)
    elif origins == ["external"]:
        queryset = queryset.filter(external_report__isnull=False)
    return queryset.select_related("program", "owner", "external_report").order_by("-created_at", "pk")


def _finding_rows(findings):
    for finding in findings:
        yield [
            finding.program.code,
            finding.source_label,
            finding.display_title,
            finding.get_severity_display(),
            (finding.owner.get_full_name() or finding.owner.get_username()) if finding.owner_id else "",
            format_date(finding.response_due_date),
            format_date(finding.remediation_due_date),
            finding.get_risk_disposition_display(),
        ]


# Financial entries --------------------------------------------------------------------------


def _can_export_entries(user) -> bool:
    return has_action_capability(user, CapabilityCode.BUDGET_MANAGE, "export")


def _entry_records(user, parameters=None) -> QuerySet:
    from governance.services.finance import entries_for, filter_entries, signed_amount

    filters = _filters(parameters)
    queryset = filter_entries(
        entries_for(user, "export"),
        year=filters.getlist("year"),
        entry_type=filters.getlist("type"),
        query=filters.get("q", ""),
        scope=filters.getlist("scope"),
        item=filters.get("item", ""),
        supplier=filters.get("supplier", ""),
        process_reference=filters.get("process_reference", ""),
        appropriation=filters.get("appropriation", ""),
        entry=filters.get("entry", ""),
    )
    from governance.services.planning_access import hidden_action_ids

    return (
        queryset.select_related("contract__supplier", "supplier", "appropriation", "budget_item__action")
        # Restricted actions the user may not read export as "Restricted", as the ledger page shows them.
        .annotate(
            action_hidden=Case(
                When(budget_item__action_id__in=hidden_action_ids(user), then=Value(True)),
                default=Value(False),
            ),
            # A reversal subtracts, as the ledger pages show it.
            signed=signed_amount(),
        )
        .order_by("-occurred_on", "reference")
    )


def _entry_action(entry) -> str:
    if not entry.budget_item.action_id:
        return ""
    return gettext("Restricted") if entry.action_hidden else entry.budget_item.action.code


def _entry_rows(entries):
    for entry in entries:
        yield [
            format_date(entry.occurred_on),
            entry.get_entry_type_display(),
            entry.reference,
            entry.contract.display_number if entry.contract_id else "",
            entry.payee.legal_name if entry.payee else "",
            entry.description,
            entry.appropriation.code if entry.appropriation_id else "",
            f"{_entry_action(entry)} · {entry.budget_item.category}" if entry.budget_item_id else "",
            entry.fiscal_year,
            entry.accrual_period.strftime("%Y-%m") if entry.accrual_period else "",
            money_number(entry.signed),
        ]


RESOURCES = {
    resource.key: resource
    for resource in (
        ExportResource(
            key="TASKS",
            label=gettext_lazy("Tasks"),
            filename="tasks",
            headers=(
                gettext_lazy("Task"),
                gettext_lazy("Project"),
                gettext_lazy("Unit"),
                gettext_lazy("Assignee or requirement"),
                gettext_lazy("Status"),
                gettext_lazy("Priority"),
                gettext_lazy("Start"),
                gettext_lazy("Due date"),
                gettext_lazy("Deadline"),
                gettext_lazy("Origin"),
            ),
            can_export=_can_export_tasks,
            records=_task_records,
            rows=_task_rows,
            filter_keys=frozenset(
                {
                    "q",
                    "status",
                    "priority",
                    "project",
                    "domain",
                    "kind",
                    "due",
                    "deadline",
                    "assignee",
                    "query",
                    "tab",
                    "view",
                    "group",
                    "personal_unit",
                    "personal_mode",
                }
            ),
        ),
        ExportResource(
            key="RISKS",
            label=gettext_lazy("Risks"),
            filename="risks",
            headers=(
                gettext_lazy("Code"),
                gettext_lazy("Risk"),
                gettext_lazy("Unit"),
                gettext_lazy("Category"),
                gettext_lazy("Owner"),
                gettext_lazy("Inherent score"),
                gettext_lazy("Residual score"),
                gettext_lazy("Response"),
                gettext_lazy("Status"),
                gettext_lazy("Deadline"),
                gettext_lazy("Next revision"),
            ),
            can_export=_can_export_risks,
            records=_risk_records,
            rows=_risk_rows,
            filter_keys=frozenset({"q", "status", "focus", "probability", "impact", "management_scope"}),
        ),
        ExportResource(
            key="FINDINGS",
            label=gettext_lazy("Compliance findings"),
            filename="findings",
            headers=(
                gettext_lazy("Program"),
                gettext_lazy("Source"),
                gettext_lazy("Finding"),
                gettext_lazy("Severity"),
                gettext_lazy("Owner"),
                gettext_lazy("Response due"),
                gettext_lazy("Remediation due"),
                gettext_lazy("Risk disposition"),
            ),
            can_export=_can_export_findings,
            records=_finding_records,
            rows=_finding_rows,
            filter_keys=frozenset({"q", "severity", "origin", "program_archived"}),
        ),
        ExportResource(
            key="FINANCIAL_ENTRIES",
            label=gettext_lazy("Financial entries"),
            filename="financial-entries",
            headers=(
                gettext_lazy("Date"),
                gettext_lazy("Type"),
                gettext_lazy("Reference"),
                gettext_lazy("Contract"),
                gettext_lazy("Supplier"),
                gettext_lazy("Description"),
                gettext_lazy("Appropriation"),
                gettext_lazy("Plan budget item"),
                gettext_lazy("Fiscal year"),
                gettext_lazy("Accrual month"),
                money_label(gettext_lazy("Amount")),
            ),
            can_export=_can_export_entries,
            records=_entry_records,
            rows=_entry_rows,
            filter_keys=frozenset(
                {
                    "q",
                    "year",
                    "type",
                    "scope",
                    "item",
                    "supplier",
                    "process_reference",
                    "appropriation",
                    "entry",
                }
            ),
        ),
    )
}


# Modules that must be enabled to create or download an export of each resource.
RESOURCE_MODULES = {
    "CONTRACTS": ("contracts-register", "exports-contracts"),
    "TASKS": ("tasks",),
    "RISKS": ("risks",),
    "FINDINGS": ("compliance", "compliance-findings"),
    "FINANCIAL_ENTRIES": ("finance",),
}


def module_enabled(request, key: str) -> bool:
    from core.module_access import availability_for_request

    return availability_for_request(request).allows(RESOURCE_MODULES.get(key, ("exports-contracts",)))


def can_export(user, key: str) -> bool:
    if key == "CONTRACTS":
        return has_action_capability(user, CapabilityCode.CONTRACTS_MANAGE, "export")
    resource = RESOURCES.get(key)
    return bool(resource and resource.can_export(user))


def can_download(export, user) -> bool:
    """Every exported row must still be exportable by the downloader."""
    resource = RESOURCES[export.resource]
    if not resource.can_export(user):
        return False
    ids = export.parameters.get("exported_ids")
    if ids is None:
        return False
    return resource.records(user).filter(pk__in=ids).count() == len(set(ids))
