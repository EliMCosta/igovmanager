from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.list_filters import (
    apply_sort,
    filter_options,
    list_filter_context,
    search_filter,
    status_tabs_context,
)
from core.models import CapabilityCode
from core.navigation import can_read_navigation
from core.permissions import authorized_queryset, has_action_capability, scope_queryset
from governance.forms import ApplicationForm, ConfigurationItemForm, ProductForm
from governance.management_views.common import _check_action_unit, _limit_form_units, _page
from governance.models import (
    Application,
    ConfigurationItem,
    ITProcess,
    Lifecycle,
    Product,
    Service,
    TopologyEdge,
    TopologyReachability,
)
from governance.services.portfolio import (
    LIFECYCLE_CAPABILITIES,
    allowed_lifecycle_targets,
    retirement_change,
    transition_lifecycle,
)
from governance.services.topology import scoped_topology_nodes

CATALOGS = {
    "product": (
        Product,
        ProductForm,
        CapabilityCode.PRODUCTS_MANAGE,
        gettext_lazy("Products"),
        gettext_lazy("New product"),
    ),
    "application": (
        Application,
        ApplicationForm,
        CapabilityCode.APPLICATIONS_MANAGE,
        gettext_lazy("Applications"),
        gettext_lazy("New application"),
    ),
    "configuration-item": (
        ConfigurationItem,
        ConfigurationItemForm,
        CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
        gettext_lazy("Configuration items"),
        gettext_lazy("New configuration item"),
    ),
}


PORTFOLIO_SORT_FIELDS = {
    "name": "name",
    "owner": ("owner__first_name", "owner__last_name", "owner__username"),
    "lifecycle": "lifecycle",
}


@login_required
def portfolio_list(request, *, kind):
    if not can_read_navigation(request.user, f"{kind}s"):
        raise PermissionDenied
    model, _, capability, title, create_label = CATALOGS[kind]
    records = scope_queryset(model.objects.select_related("unit", "owner"), request.user)
    query = request.GET.get("q", "").strip()
    status_tabs = status_tabs_context(
        request.GET,
        parameter="lifecycle",
        choices=Lifecycle.choices,
        clear_url=reverse(f"management:{kind}-list"),
    )
    lifecycle = status_tabs["status_filter_selected"]
    if query:
        records = records.filter(Q(name__icontains=query) | Q(description__icontains=query))
    if status_tabs["status_filter_invalid"]:
        records = records.none()
    elif lifecycle:
        records = filter_options(
            records,
            request.GET,
            "lifecycle",
            lifecycle,
            lambda rows, value: rows.filter(lifecycle=value) if value else rows,
        )
    records = apply_sort(records, request, PORTFOLIO_SORT_FIELDS)
    page = _page(request, records)
    filters = list_filter_context(
        clear_url=reverse(f"management:{kind}-list"),
        total=page.paginator.count,
        filter_id=f"{kind}-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Name or description")),
        ],
        active_labels=[query or None],
    )
    return render(
        request,
        "management/portfolio_list.html",
        {
            "title": title,
            "page": page,
            "external_nodes": scoped_topology_nodes(request.user)
            .filter(kind="CI")
            .exclude(external_source="")
            .filter(label__icontains=query)
            .order_by("label")[:25]
            if kind == "configuration-item"
            else [],
            "create_label": create_label,
            "create_url": reverse(f"management:{kind}-create"),
            "create_route": f"management:{kind}-create",
            "detail_route": f"management:{kind}-detail",
            "can_create": has_action_capability(request.user, capability, "create"),
            **status_tabs,
            **filters,
        },
        status=400 if status_tabs["status_filter_invalid"] else 200,
    )


@login_required
def portfolio_detail(request, pk, *, kind):
    model, _, capability, title, _ = CATALOGS[kind]
    record = get_object_or_404(
        scope_queryset(model.objects.select_related("unit", "owner"), request.user), pk=pk
    )
    from governance.catalog_versions import item_context

    catalog_context = item_context(request, kind.replace("-", "_"), record)
    if catalog_context["catalog_tab"] == "versions":
        return render(request, "management/catalog_versions.html", catalog_context)
    visible = scoped_topology_nodes(request.user)
    node = record.topology_node
    edges = TopologyEdge.objects.filter(
        Q(source=node) | Q(target=node), source__in=visible, target__in=visible
    ).select_related("source", "target")
    context = {
        **catalog_context,
        "record": record,
        "title": title,
        "is_product": kind == "product",
        "edges": edges,
        "edit_url": reverse(f"management:{kind}-edit", args=[pk]),
        "edit_route": f"management:{kind}-edit",
        "risks": scope_queryset(record.governancerisks.all(), request.user),
        "can_edit": has_action_capability(request.user, capability, "update", unit_id=str(record.unit_id)),
        "lifecycle_targets": allowed_lifecycle_targets(record),
        "lifecycle_url": reverse(f"management:{kind}-lifecycle", args=[pk]),
        "indicators": scope_queryset(record.indicators.all(), request.user),
        "plans": scope_queryset(record.continuity_plans.all(), request.user),
    }
    if kind == "product":
        from work.permissions import can_view_project_detail, project_queryset_for_user

        context["projects"] = [
            project
            for project in project_queryset_for_user(request.user, detail=True).filter(products=record)
            if can_view_project_detail(request.user, project)
        ]
        context["services"] = visible.filter(
            service__isnull=False,
            pk__in=TopologyReachability.objects.filter(descendant=node).values("ancestor_id"),
        )
        context["readable_service_ids"] = set(
            scope_queryset(
                Service.objects.filter(topology_node__in=context["services"]), request.user
            ).values_list("pk", flat=True)
        )
        context["components"] = visible.filter(
            kind__in=["APPLICATION", "CI"],
            pk__in=TopologyReachability.objects.filter(ancestor=node).values("descendant_id"),
        )
    return render(request, "management/portfolio_detail.html", context)


@login_required
@transaction.atomic
def portfolio_form(request, pk=None, *, kind):
    model, form_class, capability, _, create_label = CATALOGS[kind]
    record = get_object_or_404(scope_queryset(model.objects.all(), request.user), pk=pk) if pk else None
    action = "update" if record else "create"
    if record:
        _check_action_unit(request.user, record.unit_id, action, capability)
    elif not has_action_capability(request.user, capability, action):
        raise PermissionDenied
    form = form_class(request.POST or None, instance=record)
    _limit_form_units(form, request.user, capability, action=action)
    if request.method == "POST" and form.is_valid():
        record = form.save()
        messages.success(request, gettext("Register saved."))
        return redirect(f"management:{kind}-detail", pk=record.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Edit {value0}").format(value0=f"{record.name}") if record else create_label,
            "cancel_url": reverse(f"management:{kind}-detail", args=[pk])
            if pk
            else reverse(f"management:{kind}-list"),
        },
    )


@login_required
@require_POST
def catalog_lifecycle(request, pk, *, kind):
    model = {"service": Service, "process": ITProcess}.get(kind) or CATALOGS[kind][0]
    item = get_object_or_404(authorized_queryset(model.objects.all(), request.user), pk=pk)
    _check_action_unit(request.user, item.unit_id, "update", LIFECYCLE_CAPABILITIES[model])
    try:
        transition_lifecycle(
            item,
            request.user,
            request.POST.get("target", ""),
            reason=request.POST.get("reason", ""),
            change=retirement_change(request.user, request.POST.get("change")),
        )
        messages.success(request, gettext("Lifecycle updated."))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect(f"management:{kind}-detail", pk=pk)
