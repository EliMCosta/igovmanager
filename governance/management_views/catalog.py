from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Prefetch,
    Q,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext
from django.views.decorators.http import require_http_methods

from core.forms import picker_label
from core.holders import holds
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_options,
    filter_values,
    list_filter_context,
    search_filter,
    status_tabs_context,
)
from core.models import (
    CapabilityCode,
)
from core.navigation import can_read_navigation, navigation_read_required
from core.permissions import (
    authorized_queryset,
    has_action_capability,
    scope_queryset,
)
from governance.bpm_models import ProcessBaselineAdoption
from governance.forms import (
    ITProcessForm,
    ServiceForm,
    SupplierForm,
)
from governance.management_views.common import (
    _action_capabilities,
    _check_action_unit,
    _limit_form_units,
    _page,
    capabilities_required,
    global_capabilities_required,
)
from governance.management_views.process_instances import execution_context
from governance.models import (
    ContinuityPlan,
    FinancialEntryType,
    ITProcess,
    Lifecycle,
    PerformanceIndicator,
    Product,
    Service,
    SupplierStatus,
    contract_expired_q,
    net_financial_amount,
)
from governance.process_catalog import platform_process_groups
from governance.services import bpms_engine, process_execution
from governance.services.contracts import scoped_suppliers
from governance.services.institutional_risks import visible_risks as risks_visible_to
from governance.services.objectives import objective_catalog
from governance.services.portfolio import allowed_lifecycle_targets, hide_retired_choices
from governance.services.topology import (
    impacted_it_processes,
    process_services,
    scoped_topology_nodes,
)

SERVICE_SORT_FIELDS = {"name": "name", "unit": "unit__code", "lifecycle": "lifecycle"}


@navigation_read_required("services")
def service_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(Service.objects.select_related("unit", "owner"), request.user)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status_tabs = status_tabs_context(
        request.GET,
        parameter="lifecycle",
        choices=Lifecycle.choices,
        clear_url=reverse("management:service-list"),
        conflicts={
            "focus": {
                "active": Lifecycle.ACTIVE,
                "high": Lifecycle.ACTIVE,
                "critical": Lifecycle.ACTIVE,
            }
        },
    )
    lifecycle = status_tabs["status_filter_selected"]
    if focus not in {"", "active", "high", "critical"}:
        focus = ""
    if query:
        queryset = queryset.filter(Q(name__icontains=query) | Q(description__icontains=query))
    if status_tabs["status_filter_invalid"]:
        queryset = queryset.none()
    elif lifecycle:
        queryset = filter_options(
            queryset,
            request.GET,
            "lifecycle",
            lifecycle,
            lambda rows, value: rows.filter(lifecycle=value) if value else rows,
        )

    def _filter_focus(queryset, focus):
        if focus == "active":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE)
        elif focus == "high":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"])
        elif focus == "critical":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality="CRITICAL")
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "active", "high", "critical"}
    )
    queryset = apply_sort(queryset, request, SERVICE_SORT_FIELDS)
    page = _page(request, queryset)
    labels = {
        "active": gettext("active services"),
        "high": gettext("high or critical services"),
        "critical": gettext("critical services"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:service-list"),
        total=page.paginator.count,
        filter_id="service-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Name or description")),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("high", gettext("High or critical assets")),
                    ("critical", gettext("Critical assets")),
                ],
                empty_label=gettext("Complete catalog"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus) if focus != "active" or lifecycle != Lifecycle.ACTIVE else None,
        ],
    )
    return render(
        request,
        "management/service_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "lifecycle": lifecycle,
            "status_combinable": True,
            **status_tabs,
            **filters,
        },
        status=400 if status_tabs["status_filter_invalid"] else 200,
    )


@capabilities_required(CapabilityCode.SERVICES_MANAGE, action="create")
def service_create(request: HttpRequest) -> HttpResponse:
    form = ServiceForm(request.POST or None)
    _limit_form_units(
        form,
        request.user,
        CapabilityCode.SERVICES_MANAGE,
        action="create",
    )
    if request.method == "POST" and form.is_valid():
        service = form.save()
        messages.success(request, gettext("Service created."))
        return redirect("management:service-detail", pk=service.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New service"),
            "cancel_url": reverse("management:service-list"),
        },
    )


@login_required
def service_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_risks = risks_visible_to(request.user)
    service = get_object_or_404(
        scope_queryset(
            Service.objects.select_related("unit", "owner").prefetch_related(
                Prefetch("risks", queryset=visible_risks)
            ),
            request.user,
        ),
        pk=pk,
    )
    from governance.catalog_versions import item_context

    catalog_context = item_context(request, "service", service)
    if catalog_context["catalog_tab"] == "versions":
        return render(request, "management/catalog_versions.html", catalog_context)
    visible_nodes = scoped_topology_nodes(request.user)
    processes = impacted_it_processes(service.topology_node, visible_nodes=visible_nodes)
    return render(
        request,
        "management/service_detail.html",
        {
            **catalog_context,
            "service": service,
            "can_edit": has_action_capability(
                request.user, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(service.unit_id)
            ),
            "lifecycle_targets": allowed_lifecycle_targets(service),
            "indicators": scope_queryset(service.indicators.select_related("unit_of_measure"), request.user),
            "plans": scope_queryset(service.continuity_plans.all(), request.user),
            "lifecycle_url": reverse("management:service-lifecycle", args=[service.pk]),
            "processes": processes,
            "managing_processes": scope_queryset(service.managing_processes.all(), request.user),
            "supporting_products": scope_queryset(
                Product.objects.filter(
                    topology_node__incoming_edges__source=service.topology_node,
                    topology_node__incoming_edges__relation="DEPENDS_ON",
                ),
                request.user,
            ),
        },
    )


@capabilities_required(CapabilityCode.SERVICES_MANAGE, action="update")
def service_edit(request: HttpRequest, pk) -> HttpResponse:
    service = get_object_or_404(scope_queryset(Service.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        service.unit_id,
        "update",
        CapabilityCode.SERVICES_MANAGE,
    )
    form = ServiceForm(request.POST or None, instance=service)
    _limit_form_units(
        form,
        request.user,
        CapabilityCode.SERVICES_MANAGE,
        action="update",
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, gettext("Service updated."))
        return redirect(
            reverse("management:service-detail", args=[service.pk], fragment="service-description")
        )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Edit {value0}"), value0=f"{service.name}"),
            "heading_links": [
                {
                    "url": reverse("management:service-detail", args=[service.pk]),
                    "label": gettext("Back to service"),
                }
            ],
            "cancel_url": reverse("management:service-detail", args=[service.pk]),
        },
    )


def _process_form(request: HttpRequest, instance: ITProcess | None = None) -> ITProcessForm:
    action = "update" if instance else "create"
    writable_services = authorized_queryset(Service.objects.all(), request.user)
    # A parent must share the process's unit, so it comes from the units the action reaches.
    writable_processes = authorized_queryset(
        ITProcess.objects.all(),
        request.user,
        roles=_action_capabilities((CapabilityCode.PROCESSES_MANAGE,), action),
    )
    form = ITProcessForm(
        request.POST or None,
        instance=instance,
        services_queryset=writable_services,
        processes_queryset=writable_processes,
        user=request.user,
    )
    _limit_form_units(form, request.user, CapabilityCode.PROCESSES_MANAGE, action=action)
    hide_retired_choices(form, ("services", "managed_services", "parent"))
    if instance and not bpms_engine.can_change_owner(request.user, instance):
        for name in ("owner", "unit"):
            form.fields[name].disabled = True
            form.fields[name].help_text = bpms_engine.OWNER_LOCKED
    return form


PROCESS_SORT_FIELDS = {"code": "code", "name": "name", "review": "next_review"}


def _tree(processes):
    """Depth-first rows; a process whose parent is not listed starts its own branch."""
    listed = {row.pk for row in processes}
    children = defaultdict(list)
    for row in processes:
        children[row.parent_id if row.parent_id in listed else None].append(row)
    rows = []

    def visit(parent_id, depth):
        for row in sorted(children[parent_id], key=lambda item: (item.code, item.name)):
            row.depth = depth
            rows.append(row)
            visit(row.pk, depth + 1)

    visit(None, 0)
    return rows


@navigation_read_required("processes")
def process_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(
        ITProcess.objects.select_related("unit", "owner", "category", "parent"),
        request.user,
    )
    available = queryset.all()
    origin = request.GET.get("origin", "").strip()
    origins = [("platform", gettext("iGovManager")), ("organization", gettext("Organization"))]
    if origin not in {"", "platform", "organization"}:
        raise Http404
    if len(filter_values(request.GET, "origin", allowed=("platform", "organization"))) > 1:
        origin = ""
    if origin == "platform":
        queryset = queryset.none()
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status_tabs = status_tabs_context(
        request.GET,
        parameter="lifecycle",
        choices=Lifecycle.choices,
        clear_url=reverse("management:process-list"),
        conflicts={
            "focus": {
                "active": Lifecycle.ACTIVE,
                "high": Lifecycle.ACTIVE,
                "critical": Lifecycle.ACTIVE,
                "overdue": "",
            }
        },
    )
    lifecycle = status_tabs["status_filter_selected"]
    if focus not in {"", "active", "high", "critical", "overdue", "priority"}:
        focus = ""
    if query:
        queryset = queryset.filter(ITProcess.search_q(query))
    if status_tabs["status_filter_invalid"]:
        queryset = queryset.none()
    elif lifecycle:
        queryset = filter_options(
            queryset,
            request.GET,
            "lifecycle",
            lifecycle,
            lambda rows, value: rows.filter(lifecycle=value) if value else rows,
        )

    def _filter_focus(queryset, focus):
        if focus == "active":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE)
        elif focus == "high":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"])
        elif focus == "critical":
            queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality="CRITICAL")
        elif focus == "overdue":
            queryset = queryset.exclude(lifecycle=Lifecycle.RETIRED).filter(
                next_review__lt=timezone.localdate()
            )
        if focus == "priority":
            from governance.services import bpm

            priority_cycles = (
                bpm.visible(request.user)
                .exclude(state__in=bpm.TERMINAL)
                .filter(priority__in=["HIGH", "CRITICAL"])
            )
            queryset = queryset.filter(pk__in=priority_cycles.values("process_id"))
        return queryset

    queryset = filter_options(
        queryset,
        request.GET,
        "focus",
        focus,
        _filter_focus,
        allowed={"", "active", "high", "critical", "overdue", "priority"},
    )
    extra_controls = []
    extra_labels = []
    filter_choices = {
        "classification_level": [
            ("unclassified", gettext("Unclassified")),
            *ITProcess.ClassificationLevel.choices,
        ],
        "parent": [(str(item.pk), str(item)) for item in available.order_by("code")],
        "owner": [
            (user.pk, picker_label(user))
            for user in get_user_model()
            .objects.filter(pk__in=available.values("owner_id"))
            .order_by("first_name", "last_name", "username")
        ],
    }
    filter_titles = {
        "classification_level": gettext("Classification level"),
        "parent": gettext("Parent process"),
        "owner": gettext("Owner"),
    }
    for key, choices in filter_choices.items():
        value = request.GET.get(key, "").strip()
        options = {str(pk): label for pk, label in choices}
        extra_controls.append(
            choice_filter(
                key,
                filter_titles[key],
                value,
                choices,
                empty_label=gettext("Any owner") if key == "owner" else None,
            )
        )
        if value:
            if value not in options:
                raise Http404
            selected_values = filter_values(request.GET, key)
            if any(item not in options for item in selected_values):
                raise Http404
            queryset = queryset.filter(
                **{f"{key}__in": ["" if item == "unclassified" else item for item in selected_values]}
            )
            extra_labels.append(f"{filter_titles[key]}: {options[value]}")
    if not (query or focus or request.GET.get("sort") or any(request.GET.get(key) for key in filter_choices)):
        queryset = _tree(list(queryset))
    queryset = apply_sort(queryset, request, PROCESS_SORT_FIELDS)
    page = _page(request, queryset)
    platform_groups = platform_process_groups(
        request.GET,
        lifecycle=lifecycle,
        focus=focus,
        invalid=status_tabs["status_filter_invalid"],
    )
    platform_count = sum(len(group["processes"]) for group in platform_groups)
    labels = {
        "active": gettext("active processes"),
        "high": gettext("high or critical processes"),
        "critical": gettext("critical processes"),
        "overdue": gettext("processes overdue for review"),
        "priority": gettext("With high-priority improvements"),
    }
    if not origin:
        total = None  # Both sections show: never add their counts together.
    elif origin == "platform":
        total = platform_count
    else:
        total = page.paginator.count
    filters = list_filter_context(
        clear_url=reverse("management:process-list"),
        total=total,
        filter_id="process-filters",
        controls=[
            choice_filter("origin", gettext("Origin"), origin, origins),
            *extra_controls,
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, name, description or purpose"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("active", gettext("Active processes")),
                    ("high", gettext("High or critical processes")),
                    ("critical", gettext("Critical processes")),
                    ("overdue", gettext("Review overdue")),
                    ("priority", gettext("With high-priority improvements")),
                ],
                empty_label=gettext("Complete catalog"),
            ),
        ],
        active_labels=[
            dict(origins).get(origin),
            *extra_labels,
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
        ],
    )
    return render(
        request,
        "management/process_list.html",
        {
            "page": page,
            "can_read_catalog": True,
            "platform_groups": platform_groups,
            "platform_count": platform_count,
            "query": query,
            "focus": focus,
            "lifecycle": lifecycle,
            **status_tabs,
            **filters,
        },
        status=400 if status_tabs["status_filter_invalid"] else 200,
    )


@capabilities_required(CapabilityCode.PROCESSES_MANAGE, action="create")
def process_create(request: HttpRequest) -> HttpResponse:
    form = _process_form(request)
    parent = None
    if request.GET.get("parent"):
        try:
            parent_id = UUID(request.GET["parent"])
        except ValueError as exc:
            raise Http404 from exc
        parent = get_object_or_404(form.fields["parent"].queryset, pk=parent_id)
        _check_action_unit(request.user, parent.unit_id, "create", CapabilityCode.PROCESSES_MANAGE)
        levels = ITProcess.ClassificationLevel.values
        if parent.classification_level == ITProcess.ClassificationLevel.TASK:
            raise Http404
        form.fields["parent"].initial = parent
        form.fields["parent"].disabled = True
        form.initial.update(parent=parent.pk, unit=parent.unit_id)
        if parent.classification_level:
            form.initial["classification_level"] = levels[levels.index(parent.classification_level) + 1]
    # A process, activity or task (not a category or process group) may define its steps at once.
    from governance.management_views.process_steps import GROUPING as grouping

    form.fields["define_steps"] = forms.BooleanField(
        label=gettext_lazy("Define steps now"),
        required=False,
        initial=True,
        help_text=gettext_lazy(
            "Opens the steps editor: who does what, in which order, and how long it takes. Not for categories "
            "and process groups."
        ),
        widget=forms.CheckboxInput(attrs={"class": "ui-choice"}),
    )
    # Hidden and disabled, so not posted, for those levels (app.js data-hides-fields); the save checks too.
    form.fields["classification_level"].widget.attrs["data-hides-fields"] = " ".join(
        f"{level}:define_steps" for level in sorted(grouping)
    )
    form.layout_sections = [
        {**section, "fields": (*section["fields"], "define_steps")}
        if "classification_level" in section["fields"]
        else section
        for section in form.layout_sections
    ]
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            process = form.save()
        messages.success(request, gettext("Process created."))
        if form.cleaned_data["define_steps"] and process.classification_level not in grouping:
            from governance.services import bpm

            try:
                bpm.steps_draft(request.user, process)
            except (ValidationError, PermissionDenied) as exc:
                messages.error(request, " ".join(getattr(exc, "messages", None) or [str(exc)]))
            else:
                return redirect("management:process-steps", pk=process.pk)
        return redirect("management:process-detail", pk=process.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New process"),
            "description": gettext_lazy("Create a category, process group, process, activity or task."),
            "cancel_url": reverse("management:process-detail", args=[parent.pk])
            if parent
            else reverse("management:process-list"),
        },
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def process_detail(request: HttpRequest, pk) -> HttpResponse:
    from governance.services import bpm, process_monitoring

    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_risks = risks_visible_to(request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    visible_plans = scope_queryset(ContinuityPlan.objects.all(), request.user)
    process = get_object_or_404(
        authorized_queryset(
            ITProcess.objects.select_related("unit", "owner", "category", "parent").prefetch_related(
                Prefetch("subprocesses", queryset=visible_processes),
                Prefetch("risks", queryset=visible_risks),
                Prefetch("indicators", queryset=visible_indicators),
                Prefetch("continuity_plans", queryset=visible_plans),
            ),
            request.user,
        ),
        pk=pk,
    )
    process.objectives_for_display = [
        objective
        for objective in objective_catalog(request.user)
        if objective.display_definition
        and any(item.pk == process.pk for item in objective.display_definition.processes.all())
    ]
    visible_services = scope_queryset(Service.objects.all(), request.user)
    from governance import process_reference
    from governance.process_links import workflow_documents
    from governance.process_reference_views import document_context

    ancestors = []
    parent_id = process.parent_id
    seen = {process.pk}
    while parent_id and parent_id not in seen:
        ancestor = visible_processes.filter(pk=parent_id).first()
        if ancestor is None:
            break
        ancestors.insert(0, ancestor)
        seen.add(ancestor.pk)
        parent_id = ancestor.parent_id
    cycles = bpm.visible(request.user).filter(process=process)
    baseline = bpm.latest_baseline(process)
    if baseline and not cycles.filter(pk=baseline.cycle_id).exists():
        baseline = None
    can_create = has_action_capability(
        request.user, CapabilityCode.PROCESSES_MANAGE, "create", unit_id=str(process.unit_id)
    )
    from governance.services.portfolio import retirement_changes

    can_edit = has_action_capability(
        request.user, CapabilityCode.PROCESSES_MANAGE, "update", unit_id=str(process.unit_id)
    )
    critical = bpm.requires_change(process)
    lifecycle_targets = [
        target
        for target in allowed_lifecycle_targets(process)
        # A process that is not critical retires by its owner's hand.
        if not (
            process.lifecycle == Lifecycle.RETIRING
            and target[0] == Lifecycle.RETIRED
            and not critical
            and not holds(request.user, process, "owner")
        )
    ]
    readable_workflows = process_execution.readable_processes(request.user)
    supporting_workflows = [
        {
            **row,
            "can_monitor": row["key"] in readable_workflows,
            "instrumented": row["key"] in process_execution.BY_PROCESS,
        }
        for row in workflow_documents(process)
    ]
    from governance.management_views.process_steps import model_context

    adoption = (
        ProcessBaselineAdoption.objects.filter(process=process)
        .select_related("revision", "accepted_by")
        .first()
        if baseline
        else None
    )
    return render(
        request,
        "management/process_detail.html",
        {
            **process_monitoring.workspace(request.user, process),
            **model_context(request.user, process, cycles, adoption, can_edit),
            **execution_context(request.user, process),
            **(
                document_context(process.reference_snapshot, request, process)
                if process.reference_key
                else {}
            ),
            # A reference later dropped from the platform catalog keeps only its frozen snapshot.
            "reference_current": process.reference_key in process_reference.entries(),
            "reference_newer": bool(
                process.reference_key and process.reference_version != process_reference.catalog()["version"]
            ),
            "process": process,
            "supporting_workflows": supporting_workflows,
            "services": process_services(process, visible_services),
            "managed_services": visible_services.filter(managing_processes=process),
            "ancestors": ancestors,
            "breadcrumb_ancestors": [
                {"label": row.name, "url": reverse("management:process-detail", args=[row.pk])}
                for row in ancestors
            ],
            "cycles": cycles,
            "open_cycle": cycles.exclude(state__in=bpm.TERMINAL).first(),
            "baseline": baseline,
            "can_create": can_create,
            "can_create_indicator": has_action_capability(
                request.user, CapabilityCode.INDICATORS_MANAGE, "create", unit_id=str(process.unit_id)
            ),
            "can_create_continuity": has_action_capability(
                request.user, CapabilityCode.CONTINUITY_MANAGE, "create", unit_id=str(process.unit_id)
            ),
            "can_add_child": can_create
            and process.classification_level != ITProcess.ClassificationLevel.TASK,
            "can_edit": can_edit,
            "critical": critical,
            "adoption": adoption,
            "lifecycle_targets": lifecycle_targets if can_edit else [],
            "lifecycle_url": reverse("management:process-lifecycle", args=[process.pk]),
            "ask_retirement_change": critical and process.lifecycle == Lifecycle.RETIRING,
            "retirement_changes": authorized_queryset(retirement_changes(process), request.user)
            if critical and process.lifecycle == Lifecycle.RETIRING
            else (),
        },
    )


@capabilities_required(CapabilityCode.PROCESSES_MANAGE, action="update")
def process_edit(request: HttpRequest, pk) -> HttpResponse:
    from work.project_services import lock_graph

    saving = request.method == "POST"
    with transaction.atomic():
        if saving:
            lock_graph()
        processes = authorized_queryset(ITProcess.objects.all(), request.user)
        if saving:
            processes = processes.select_for_update(of=("self",))
        process = get_object_or_404(processes, pk=pk)
        _check_action_unit(request.user, process.unit_id, "update", CapabilityCode.PROCESSES_MANAGE)
        form = _process_form(request, process)
        if saving and form.is_valid():
            form.save()
            messages.success(request, gettext("Process updated."))
            return redirect("management:process-detail", pk=process.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Edit {value0}"), value0=f"{process.name}"),
            "cancel_url": reverse("management:process-detail", args=[process.pk]),
        },
    )


SUPPLIER_SORT_FIELDS = {
    "name": "legal_name",
    "trade_name": "trade_name",
    "tax_id": "tax_id",
    "status": "status",
}


@navigation_read_required("suppliers")
@require_http_methods(["GET", "HEAD"])
def supplier_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_suppliers(request.user)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status_tabs = status_tabs_context(
        request.GET,
        parameter="status",
        choices=SupplierStatus.choices,
        clear_url=reverse("management:supplier-list"),
        conflicts={"focus": {"visible": "", "blocked": SupplierStatus.BLOCKED}},
    )
    status = status_tabs["status_filter_selected"]
    if focus not in {"", "visible", "blocked"}:
        focus = ""
    if query:
        queryset = queryset.filter(
            Q(legal_name__icontains=query) | Q(trade_name__icontains=query) | Q(tax_id__icontains=query)
        )
    if status_tabs["status_filter_invalid"]:
        queryset = queryset.none()
    elif status:
        queryset = filter_options(
            queryset,
            request.GET,
            "status",
            status,
            lambda rows, value: rows.filter(status=value) if value else rows,
        )

    def _filter_focus(queryset, focus):
        if focus == "blocked":
            queryset = queryset.currently_blocked()
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "visible", "blocked"}
    )
    queryset = apply_sort(queryset, request, SUPPLIER_SORT_FIELDS)
    page = _page(request, queryset)
    focus_labels = {
        "visible": gettext("all visible suppliers"),
        "blocked": gettext("blocked suppliers"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:supplier-list"),
        total=page.paginator.count,
        filter_id="supplier-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Legal name, trade name or tax identifier"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("visible", gettext("Visible in my scope")),
                    ("blocked", pgettext("supplier status", "Blocked")),
                ],
                empty_label=gettext("Everyone in my scope"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            focus_labels.get(focus),
        ],
    )
    return render(
        request,
        "management/supplier_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **status_tabs,
            **filters,
        },
        status=400 if status_tabs["status_filter_invalid"] else 200,
    )


@global_capabilities_required(CapabilityCode.SUPPLIERS_MANAGE, action="create")
@require_http_methods(["GET", "HEAD", "POST"])
def supplier_create(request: HttpRequest) -> HttpResponse:
    form = SupplierForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            supplier = form.save()
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Supplier created."))
            return redirect("management:supplier-detail", pk=supplier.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New supplier"),
            "cancel_url": reverse("management:supplier-list"),
        },
    )


@navigation_read_required("suppliers")
@require_http_methods(["GET", "HEAD"])
def supplier_detail(request: HttpRequest, pk) -> HttpResponse:
    from core.unit_scope import authorization_only

    with authorization_only(request.user):
        supplier = get_object_or_404(scoped_suppliers(request.user).select_related("category"), pk=pk)
    contracts = scope_queryset(supplier.contracts.select_related("unit"), request.user)
    can_view_evaluations = can_read_navigation(request.user, "supplier-performance")
    evaluations = (
        list(
            scope_queryset(
                supplier.evaluations.select_related("unit", "evaluator"), request.user
            ).order_by("-period_end", "-pk")[:21]
        )
        if can_view_evaluations
        else []
    )
    return render(
        request,
        "management/supplier_detail.html",
        {
            "supplier": supplier,
            "contracts": contracts,
            "evaluations": evaluations[:20],
            "more_evaluations": len(evaluations) > 20,
            "can_view_evaluations": can_view_evaluations,
            "active_contracts": contracts.filter(active=True)
            .exclude(contract_expired_q(timezone.localdate()))
            .count(),
            "ledger": _supplier_ledger(request, supplier),
        },
    )


def _supplier_ledger(request, supplier) -> dict | None:
    """Net committed, recognized and paid to the supplier in the ledger the user reads."""
    from core.module_access import availability_for_request
    from governance.services.finance import entries_for

    if not availability_for_request(request).enabled("finance") or not can_read_navigation(
        request.user, "finance"
    ):
        return None
    entries = entries_for(request.user).filter(Q(contract__supplier=supplier) | Q(supplier=supplier))
    return {
        "committed": net_financial_amount(entries, FinancialEntryType.COMMITMENT),
        "settled": net_financial_amount(entries, FinancialEntryType.SETTLEMENT),
        "paid": net_financial_amount(entries, FinancialEntryType.PAYMENT),
    }


@global_capabilities_required(CapabilityCode.SUPPLIERS_MANAGE, action="update")
@require_http_methods(["GET", "HEAD", "POST"])
def supplier_edit(request: HttpRequest, pk) -> HttpResponse:
    from core.unit_scope import authorization_only
    from work.project_services import lock_graph

    saving = request.method == "POST"
    with transaction.atomic():
        if saving:
            lock_graph()
        with authorization_only(request.user):
            suppliers = scoped_suppliers(request.user)
            if saving:
                suppliers = suppliers.select_for_update(of=("self",))
            supplier = get_object_or_404(suppliers, pk=pk)
        form = SupplierForm(request.POST or None, instance=supplier)
        if saving and form.is_valid():
            try:
                form.save()
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, gettext("Supplier updated."))
                return redirect("management:supplier-detail", pk=supplier.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Edit {value0}"), value0=f"{supplier.legal_name}"),
            "cancel_url": reverse("management:supplier-detail", args=[supplier.pk]),
        },
    )
