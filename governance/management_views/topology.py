from __future__ import annotations

import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import (
    Q,
)
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import (
    AuditEvent,
    CapabilityCode,
)
from core.permissions import action_capability_candidates, has_action_capability
from core.spreadsheets import neutralize_spreadsheet_cell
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


@login_required
def topology(request: HttpRequest) -> HttpResponse:
    nodes = scoped_topology_nodes(request.user, TopologyNode.objects.select_related("unit"))
    query = request.GET.get("q", "").strip()
    root_id = request.GET.get("root")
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
            "can_edit_edges": has_action_capability(
                request.user, CapabilityCode.TOPOLOGY_MANAGE, "update"
            ),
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
                "Pesquisar",
                query,
                placeholder="Rótulo, origem, identificador ou observação",
            ),
            choice_filter(
                "type",
                "Tipo",
                inventory_type,
                [("nodes", "Nós ativos"), ("relations", "Relações visíveis")],
                empty_label="Nós ativos",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
            "relações visíveis" if inventory_type == "relations" else None,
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
            "dependency_kinds": ((NodeKind.CI, "Item de configuração"), (NodeKind.CONTRACT, "Contrato")),
        },
    )


class _CsvEcho:
    def write(self, value):
        return value


@login_required
def topology_matrix_export(request: HttpRequest) -> StreamingHttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.TOPOLOGY_MANAGE,
        "export",
        unit_id=None,
    ):
        raise PermissionDenied
    nodes = scoped_topology_nodes(request.user)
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
    writer = csv.writer(_CsvEcho(), delimiter=";")

    def rows():
        yield "\ufeff" + writer.writerow(
            ["Tipo do consumidor", "Consumidor", "Tipo da dependência", "Dependência", "Profundidade"]
        )
        for item in relations.iterator(chunk_size=1000):
            yield writer.writerow(
                [
                    neutralize_spreadsheet_cell(item.ancestor.get_kind_display()),
                    neutralize_spreadsheet_cell(item.ancestor.label),
                    neutralize_spreadsheet_cell(item.descendant.get_kind_display()),
                    neutralize_spreadsheet_cell(item.descendant.label),
                    item.depth,
                ]
            )

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="matriz-topologia.csv"'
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
        messages.success(request, "Escopo do nó atualizado.")
        return redirect(f"{reverse('management:topology')}?root={node.pk}")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Definir unidade de {node.label}",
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
            request, "Relação atualizada na topologia." if edge else "Relação adicionada à topologia."
        )
        return redirect(f"{reverse('management:topology')}?root={saved.source_id}")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Editar relação" if edge else "Nova relação",
            "submit_confirmation": "Confirma a alteração desta relação de dependência?" if edge else "",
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
            messages.error(request, "Informe a justificativa para remover a relação.")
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
            messages.success(request, "Relação removida e matriz de alcance recalculada.")
            return redirect(f"{reverse('management:topology')}?root={source_id}")
    return render(
        request,
        "management/confirm_action.html",
        {
            "title": "Remover relação",
            "description": str(edge),
            "warning": "A relação será removida da topologia e o impacto transitivo será recalculado.",
            "submit_label": "Remover relação",
            "cancel_url": f"{reverse('management:topology')}?root={edge.source_id}",
        },
    )
