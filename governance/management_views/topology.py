from __future__ import annotations

from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import (
    Q,
)
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import (
    AuditEvent,
    CapabilityCode,
)
from core.navigation import navigation_read_required
from core.permissions import action_capability_candidates, has_action_capability
from core.spreadsheets import CsvEcho, safe_csv_writer
from core.unit_scope import apply_analysis_scope
from governance.forms import (
    TopologyEdgeForm,
    TopologyNodeScopeForm,
)
from governance.management_views.common import (
    _limit_form_units,
    _page,
    capabilities_required,
)
from governance.models import (
    NodeKind,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    scoped_topology_nodes,
)


@navigation_read_required("topology")
def topology(request: HttpRequest) -> HttpResponse:
    nodes = scoped_topology_nodes(request.user, TopologyNode.objects.select_related("unit"))
    query = request.GET.get("q", "").strip()
    root_id = request.GET.get("root")
    if root_id:
        try:
            root_id = UUID(root_id)
        except ValueError:
            raise Http404 from None
    try:
        depth = min(max(int(request.GET.get("depth", 2)), 1), 6)
    except (TypeError, ValueError):
        depth = 2
    matching_nodes = nodes
    if query:
        matching_nodes = matching_nodes.filter(
            Q(label__icontains=query) | Q(external_id__icontains=query) | Q(external_source__icontains=query)
        )
    root = get_object_or_404(nodes, pk=root_id) if root_id else (matching_nodes.first() or nodes.first())
    node_options = list(matching_nodes.order_by("kind", "label")[:30])
    if root and all(item.pk != root.pk for item in node_options):
        node_options.insert(0, root)
    impacted_services = impacted_business_services(root, visible_nodes=nodes) if root else []
    impacted_processes = impacted_it_processes(root, visible_nodes=nodes) if root else []
    graph = graph_payload(root, max_depth=depth, visible_nodes=nodes) if root else {"nodes": [], "edges": []}
    graph_node_ids = [item["data"]["id"] for item in graph["nodes"]]
    graph_relations = (
        TopologyEdge.objects.filter(source_id__in=graph_node_ids, target_id__in=graph_node_ids)
        .select_related("source", "target")
        .order_by("source__label", "target__label")
        if root
        else TopologyEdge.objects.none()
    )
    related_edges = (
        TopologyEdge.objects.filter(
            Q(source=root) | Q(target=root),
            source_id__in=nodes.values("id"),
            target_id__in=nodes.values("id"),
        ).select_related("source", "target")
        if root
        else TopologyEdge.objects.none()
    )
    return render(
        request,
        "management/topology.html",
        {
            "nodes": node_options,
            "root": root,
            "query": query,
            "depth": depth,
            "graph_relations": graph_relations,
            "related_edges": related_edges,
            "impacted_services": impacted_services,
            "impacted_processes": impacted_processes,
            "can_scope_node": bool(root and root.kind == NodeKind.CI and root.external_source),
            "can_edit_edges": has_action_capability(request.user, CapabilityCode.TOPOLOGY_MANAGE, "update"),
        },
    )


@login_required
def topology_inventory_list(request: HttpRequest) -> HttpResponse:
    inventory_type = request.GET.get("type", "nodes").strip()
    query = request.GET.get("q", "").strip()
    if inventory_type not in {"nodes", "relations"}:
        inventory_type = "nodes"
    visible_nodes = scoped_topology_nodes(
        request.user,
        TopologyNode.objects.select_related("unit", "service", "process", "contract", "supplier"),
    )
    visible_node_ids = visible_nodes.order_by().values("pk")
    if inventory_type == "nodes":
        records = visible_nodes.filter(active=True)
        if query:
            records = records.filter(
                Q(label__icontains=query)
                | Q(external_id__icontains=query)
                | Q(external_source__icontains=query)
            )
    else:
        records = TopologyEdge.objects.filter(
            source_id__in=visible_node_ids,
            target_id__in=visible_node_ids,
        ).select_related("source__unit", "target__unit")
        if query:
            records = records.filter(
                Q(source__label__icontains=query)
                | Q(target__label__icontains=query)
                | Q(notes__icontains=query)
            )
    page = _page(request, records)
    filters = list_filter_context(
        clear_url=reverse("management:topology-inventory-list"),
        total=page.paginator.count,
        filter_id="topology-inventory-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Label, origin, identifier or observation"),
            ),
            choice_filter(
                "type",
                gettext("Type"),
                inventory_type,
                [("nodes", gettext("We are active.")), ("relations", gettext("Visible relations"))],
                empty_label=gettext("We are active."),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            gettext("visible relationships") if inventory_type == "relations" else None,
        ],
    )
    return render(
        request,
        "management/topology_inventory_list.html",
        {
            "page": page,
            "inventory_type": inventory_type,
            "query": query,
            **filters,
        },
    )


@login_required
def topology_graph(request: HttpRequest, pk) -> JsonResponse:
    nodes = scoped_topology_nodes(request.user)
    node = get_object_or_404(nodes, pk=pk)
    try:
        depth = min(max(int(request.GET.get("depth", 2)), 1), 6)
    except (TypeError, ValueError):
        depth = 2
    return JsonResponse(graph_payload(node, max_depth=depth, visible_nodes=nodes))


@login_required
def topology_matrix(request: HttpRequest) -> HttpResponse:
    consumer_query = request.GET.get("consumer", "").strip()
    dependency_query = request.GET.get("dependency", "").strip()
    dependency_kind = request.GET.get("kind", "").strip()
    matrix = dependency_matrix(
        scoped_topology_nodes(request.user),
        consumer_query=consumer_query,
        dependency_query=dependency_query,
        dependency_kind=dependency_kind,
    )
    return render(
        request,
        "management/topology_matrix.html",
        {
            "matrix": matrix,
            "consumer_query": consumer_query,
            "dependency_query": dependency_query,
            "dependency_kind": dependency_kind,
            "dependency_kinds": (
                (NodeKind.CI, gettext("Configuration Item")),
                (NodeKind.CONTRACT, gettext("Contract")),
            ),
        },
    )


@login_required
def topology_matrix_export(request: HttpRequest) -> StreamingHttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.TOPOLOGY_MANAGE,
        "export",
        unit_id=None,
    ):
        raise PermissionDenied
    # Rows need the export action in their own unit, not merely read access there.
    nodes = scoped_topology_nodes(
        request.user, roles=action_capability_candidates(CapabilityCode.TOPOLOGY_MANAGE, "export")
    )
    nodes = apply_analysis_scope(nodes, getattr(request, "analysis_scope", None))
    consumers = nodes.filter(kind__in=[NodeKind.IT_PROCESS, NodeKind.BUSINESS_SERVICE])
    dependencies = nodes.filter(kind__in=[NodeKind.CI, NodeKind.CONTRACT])
    if query := request.GET.get("consumer", "").strip():
        consumers = consumers.filter(label__icontains=query)
    if query := request.GET.get("dependency", "").strip():
        dependencies = dependencies.filter(label__icontains=query)
    if kind := request.GET.get("kind", "").strip():
        if kind in {NodeKind.CI, NodeKind.CONTRACT}:
            dependencies = dependencies.filter(kind=kind)
    relations = (
        TopologyReachability.objects.filter(
            ancestor_id__in=consumers.values("id"),
            descendant_id__in=dependencies.values("id"),
        )
        .select_related("ancestor", "descendant")
        .order_by("ancestor__label", "descendant__label")
    )
    writer = safe_csv_writer(CsvEcho(), delimiter=";")

    def rows():
        yield "\ufeff" + writer.writerow(
            [
                gettext("Consumer type"),
                gettext("Consumer"),
                gettext("Dependency Type"),
                gettext("Dependence"),
                gettext("Depth"),
            ]
        )
        for item in relations.iterator(chunk_size=1000):
            yield writer.writerow(
                [
                    item.ancestor.get_kind_display(),
                    item.ancestor.label,
                    item.descendant.get_kind_display(),
                    item.descendant.label,
                    item.depth,
                ]
            )

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="topology-matrix.csv"'
    return response


@capabilities_required(CapabilityCode.TOPOLOGY_MANAGE, action="update")
def topology_node_scope(request: HttpRequest, pk) -> HttpResponse:
    node = get_object_or_404(
        scoped_topology_nodes(
            request.user,
            roles=action_capability_candidates(
                CapabilityCode.TOPOLOGY_MANAGE,
                "update",
            ),
        )
        .filter(kind=NodeKind.CI)
        .exclude(external_source=""),
        pk=pk,
    )
    form = TopologyNodeScopeForm(request.POST or None, instance=node)
    _limit_form_units(
        form,
        request.user,
        CapabilityCode.TOPOLOGY_MANAGE,
        action="update",
    )
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if unit and not has_action_capability(
            request.user,
            CapabilityCode.TOPOLOGY_MANAGE,
            "update",
            unit_id=str(unit.pk),
        ):
            raise PermissionDenied
        form.save()
        messages.success(request, gettext("Node scope updated."))
        return redirect(f"{reverse('management:topology')}?root={node.pk}")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Set unit of {value0}"), value0=f"{node.label}"),
            "cancel_url": f"{reverse('management:topology')}?root={node.pk}",
        },
    )


@login_required
def edge_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not has_action_capability(request.user, CapabilityCode.TOPOLOGY_MANAGE, action):
        raise PermissionDenied
    allowed_nodes = scoped_topology_nodes(
        request.user,
        roles=action_capability_candidates(CapabilityCode.TOPOLOGY_MANAGE, action),
    )
    edge = (
        get_object_or_404(
            TopologyEdge.objects.select_related("source", "target").filter(
                source_id__in=allowed_nodes.values("id"),
                target_id__in=allowed_nodes.values("id"),
            ),
            pk=pk,
        )
        if pk
        else None
    )
    form = TopologyEdgeForm(request.POST or None, instance=edge)
    form.fields["source"].queryset = allowed_nodes
    form.fields["target"].queryset = allowed_nodes
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(
            request,
            gettext("Relation updated in topology.") if edge else gettext("Relationship added to topology."),
        )
        return redirect(f"{reverse('management:topology')}?root={saved.source_id}")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Edit Relationship") if edge else gettext("New Relationship"),
            "submit_confirmation": gettext("Do you confirm the change in this dependency relationship?")
            if edge
            else "",
            "cancel_url": (
                f"{reverse('management:topology')}?root={edge.source_id}"
                if edge
                else reverse("management:topology")
            ),
        },
    )


@capabilities_required(CapabilityCode.TOPOLOGY_MANAGE, action="delete")
def edge_delete(request: HttpRequest, pk) -> HttpResponse:
    allowed_nodes = scoped_topology_nodes(
        request.user,
        roles=action_capability_candidates(
            CapabilityCode.TOPOLOGY_MANAGE,
            "delete",
        ),
    )
    edge = get_object_or_404(
        TopologyEdge.objects.select_related("source", "target").filter(
            source_id__in=allowed_nodes.values("id"),
            target_id__in=allowed_nodes.values("id"),
        ),
        pk=pk,
    )
    if request.method == "POST":
        reason = request.POST.get("reason", "").strip()
        if not reason:
            messages.error(request, gettext("Inform the justification for removing the relationship."))
        else:
            source_id = edge.source_id
            with transaction.atomic():
                edge = (
                    TopologyEdge.objects.select_for_update()
                    .select_related("source", "target")
                    .get(pk=edge.pk)
                )
                AuditEvent.append(
                    action="TOPOLOGY_EDGE_REMOVED",
                    object_type="governance.topologyedge",
                    object_id=str(edge.pk),
                    actor=request.user,
                    source="WEB",
                    before={
                        "source": str(edge.source_id),
                        "target": str(edge.target_id),
                        "relation": edge.relation,
                        "notes": edge.notes,
                    },
                    metadata={"reason": reason},
                )
                edge.delete()
            messages.success(request, gettext("Recalculated relationship and range matrix."))
            return redirect(f"{reverse('management:topology')}?root={source_id}")
    return render(
        request,
        "management/confirm_action.html",
        {
            "title": gettext_lazy("Remove relation"),
            "description": str(edge),
            "warning": gettext(
                "The relationship will be removed from the topology and the transitive impact will be recalculated."
            ),
            "submit_label": gettext("Remove relation"),
            "cancel_url": f"{reverse('management:topology')}?root={edge.source_id}",
        },
    )
