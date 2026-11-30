from __future__ import annotations

from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q, QuerySet
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import globally_scoped, permitted_unit_ids
from core.unit_scope import active_unit_scope
from governance.models import (
    ITProcess,
    NodeKind,
    RelationKind,
    Service,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)

SERVICE_LIKE = {
    NodeKind.BUSINESS_SERVICE,
    NodeKind.TECHNICAL_SERVICE,
    NodeKind.PRODUCT,
    NodeKind.APPLICATION,
    NodeKind.CI,
}

ALLOWED_RELATIONS = {
    RelationKind.DEPENDS_ON: (
        SERVICE_LIKE,
        {NodeKind.TECHNICAL_SERVICE, NodeKind.PRODUCT, NodeKind.APPLICATION, NodeKind.CI},
    ),
    RelationKind.COMPOSED_OF: (SERVICE_LIKE, SERVICE_LIKE),
    RelationKind.SUPPORTED_BY: (SERVICE_LIKE, {NodeKind.CONTRACT}),
    RelationKind.HOSTED_ON: ({NodeKind.APPLICATION, NodeKind.CI}, {NodeKind.CI}),
    RelationKind.PROVIDED_BY: (SERVICE_LIKE | {NodeKind.CONTRACT}, {NodeKind.SUPPLIER}),
}


def _path_exists_without_edge(start_id, destination_id, excluded_edge_id=None) -> bool:
    adjacency: dict[object, list[object]] = defaultdict(list)
    edges = TopologyEdge.objects.all()
    if excluded_edge_id:
        edges = edges.exclude(pk=excluded_edge_id)
    for source_id, target_id in edges.values_list("source_id", "target_id"):
        adjacency[source_id].append(target_id)
    seen = {start_id}
    queue = deque([start_id])
    while queue:
        current = queue.popleft()
        for target in adjacency[current]:
            if target == destination_id:
                return True
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return False


def validate_edge(edge: TopologyEdge) -> None:
    if not edge.source_id or not edge.target_id:
        return
    if edge.source_id == edge.target_id:
        raise ValidationError(gettext("A node can't depend on itself."))
    if (
        edge.source.kind == NodeKind.PRODUCT
        and edge.relation == RelationKind.COMPOSED_OF
        and edge.target.kind not in {NodeKind.APPLICATION, NodeKind.CI}
    ):
        raise ValidationError(
            {"relation": gettext("Products are composed of applications and configuration items.")}
        )
    if edge.target.kind == NodeKind.PRODUCT and (
        edge.relation != RelationKind.DEPENDS_ON
        or edge.source.kind not in {NodeKind.BUSINESS_SERVICE, NodeKind.TECHNICAL_SERVICE}
    ):
        raise ValidationError(
            {"relation": gettext("A product can be dependent on a business or technical service.")}
        )
    if edge.relation not in ALLOWED_RELATIONS:
        raise ValidationError({"relation": gettext("Select a valid relationship type.")})
    allowed_sources, allowed_targets = ALLOWED_RELATIONS[edge.relation]
    process_service_dependency = (
        edge.relation == RelationKind.DEPENDS_ON
        and edge.source.kind == NodeKind.IT_PROCESS
        and edge.target.kind in SERVICE_LIKE
    )
    if not process_service_dependency and (
        edge.source.kind not in allowed_sources or edge.target.kind not in allowed_targets
    ):
        raise ValidationError(
            {
                "relation": (
                    gettext("Invalid combination: {value0} → {value1} for {value2}.").format(
                        value0=f"{edge.source.get_kind_display()}",
                        value1=f"{edge.target.get_kind_display()}",
                        value2=f"{edge.get_relation_display().lower()}",
                    )
                )
            }
        )
    if edge.pk and TopologyEdge.objects.filter(pk=edge.pk).exists():
        creates_cycle = _path_exists_without_edge(edge.target_id, edge.source_id, edge.pk)
    else:
        creates_cycle = (
            TopologyReachability.objects.filter(
                ancestor_id=edge.target_id,
                descendant_id=edge.source_id,
            )
            .exclude(depth=0)
            .exists()
        )
    if creates_cycle:
        raise ValidationError(gettext("The relationship would create a cycle in topology."))


_defer_rebuild_depth: ContextVar[int] = ContextVar("topology_defer_rebuild_depth", default=0)
_defer_rebuild_dirty: ContextVar[bool] = ContextVar("topology_defer_rebuild_dirty", default=False)


@contextmanager
def defer_topology_rebuild():
    """Coalesce multiple topology edge deletes/updates within one operation into a single rebuild."""
    depth = _defer_rebuild_depth.get()
    token = _defer_rebuild_depth.set(depth + 1)
    dirty_token = _defer_rebuild_dirty.set(False) if depth == 0 else None
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        needs_rebuild = depth == 0 and _defer_rebuild_dirty.get()
        _defer_rebuild_depth.reset(token)
        if dirty_token is not None:
            _defer_rebuild_dirty.reset(dirty_token)
        if needs_rebuild and succeeded and not connection.needs_rollback:
            rebuild_closure()


def _rebuild_postgresql() -> None:
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM governance_topologyreachability")
        cursor.execute(
            """
            INSERT INTO governance_topologyreachability (ancestor_id, descendant_id, depth)
            SELECT id, id, 0 FROM governance_topologynode
            """
        )
        # Iterative shortest-path BFS frontier: every (ancestor, descendant) pair is inserted
        # at most once at its minimum depth, avoiding O(2^|V|) simple-path enumeration in DAGs.
        depth = 0
        while True:
            depth += 1
            cursor.execute(
                """
                INSERT INTO governance_topologyreachability (ancestor_id, descendant_id, depth)
                SELECT DISTINCT r.ancestor_id, edge.target_id, %s
                FROM governance_topologyreachability r
                JOIN governance_topologyedge edge ON edge.source_id = r.descendant_id
                WHERE r.depth = %s
                ON CONFLICT (ancestor_id, descendant_id) DO NOTHING
                """,
                [depth, depth - 1],
            )
            if cursor.rowcount == 0:
                break


def _rebuild_portable() -> None:
    node_ids = list(TopologyNode.objects.values_list("id", flat=True))
    adjacency: dict[object, list[object]] = defaultdict(list)
    for source_id, target_id in TopologyEdge.objects.values_list("source_id", "target_id"):
        adjacency[source_id].append(target_id)
    rows: list[TopologyReachability] = []
    for start in node_ids:
        distances = {start: 0}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            for target in adjacency[current]:
                if target not in distances:
                    distances[target] = distances[current] + 1
                    queue.append(target)
        rows.extend(
            TopologyReachability(ancestor_id=start, descendant_id=target, depth=depth)
            for target, depth in distances.items()
        )
    TopologyReachability.objects.all().delete()
    TopologyReachability.objects.bulk_create(rows, batch_size=2000)


def lock_closure() -> None:
    """Serialize edge writes from before their cycle check to commit; the task graph comes first."""
    from work.project_services import lock_graph

    lock_graph()
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_048])


@transaction.atomic
def add_edge_to_closure(edge: TopologyEdge) -> None:
    """Expand the closure after one validated edge without rebuilding the graph."""
    if connection.vendor != "postgresql":
        _rebuild_portable()
        return
    lock_closure()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO governance_topologyreachability (ancestor_id, descendant_id, depth)
            SELECT ancestors.ancestor_id,
                   descendants.descendant_id,
                   ancestors.depth + 1 + descendants.depth
            FROM governance_topologyreachability ancestors
            CROSS JOIN governance_topologyreachability descendants
            WHERE ancestors.descendant_id = %s
              AND descendants.ancestor_id = %s
            ON CONFLICT (ancestor_id, descendant_id)
            DO UPDATE SET depth = LEAST(
                governance_topologyreachability.depth,
                EXCLUDED.depth
            )
            """,
            [edge.source_id, edge.target_id],
        )


@transaction.atomic
def rebuild_closure() -> None:
    if _defer_rebuild_depth.get() > 0:
        _defer_rebuild_dirty.set(True)
        return
    if connection.vendor == "postgresql":
        lock_closure()
        _rebuild_postgresql()
    else:
        _rebuild_portable()


def scoped_topology_nodes(user, queryset: QuerySet | None = None, roles: tuple[str, ...] | None = None):
    from core.visibility import hidden_records
    from governance.models import ITProcess

    queryset = queryset if queryset is not None else TopologyNode.objects.all()
    if roles is None:
        roles = (CapabilityCode.TOPOLOGY_MANAGE,)
    unit_ids = None if globally_scoped(user, roles) else permitted_unit_ids(user, roles)
    nodes = topology_nodes_for_units(queryset, unit_ids, active_unit_scope(user))
    return nodes.exclude(process__in=hidden_records(ITProcess, user))


def topology_nodes_for_units(queryset, unit_ids, scope):
    from governance.services.contracts import suppliers_for_units

    if unit_ids is None and scope is None:
        return queryset
    direct = Q(supplier__isnull=True)
    if unit_ids is not None:
        direct &= Q(unit_id__in=unit_ids)
    if scope is not None:
        direct &= scope.query()
    suppliers = suppliers_for_units(unit_ids, scope)
    return queryset.filter(direct | Q(supplier_id__in=suppliers.values("pk")))


def graph_payload(
    root: TopologyNode,
    *,
    max_depth: int = 2,
    limit: int = 500,
    visible_nodes: QuerySet | None = None,
) -> dict:
    nodes_queryset = visible_nodes if visible_nodes is not None else TopologyNode.objects.all()
    visible_ids = nodes_queryset.values("id")
    descendants = list(
        TopologyReachability.objects.filter(ancestor=root, depth__lte=max_depth)
        .order_by("depth")
        .filter(descendant_id__in=visible_ids)
        .values_list("descendant_id", flat=True)[:limit]
    )
    ancestors = list(
        TopologyReachability.objects.filter(descendant=root, depth__lte=max_depth)
        .order_by("depth")
        .filter(ancestor_id__in=visible_ids)
        .values_list("ancestor_id", flat=True)[:limit]
    )
    node_ids = list(dict.fromkeys([root.id, *descendants, *ancestors]))
    truncated = len(node_ids) > limit or len(descendants) >= limit or len(ancestors) >= limit
    node_ids = node_ids[:limit]
    nodes = nodes_queryset.filter(id__in=node_ids)
    edges = TopologyEdge.objects.filter(source_id__in=node_ids, target_id__in=node_ids)
    return {
        "nodes": [
            {
                "data": {
                    "id": str(node.id),
                    "label": node.label,
                    "kind": node.kind,
                    "kind_label": node.get_kind_display(),
                }
            }
            for node in nodes
        ],
        "edges": [
            {
                "data": {
                    "id": str(edge.id),
                    "source": str(edge.source_id),
                    "target": str(edge.target_id),
                    "relation": edge.relation,
                    "label": edge.get_relation_display(),
                }
            }
            for edge in edges
        ],
        "truncated": truncated,
    }


def impacted_business_services(node: TopologyNode, *, visible_nodes: QuerySet | None = None):
    """Return business services that transitively consume the selected dependency."""
    queryset = visible_nodes if visible_nodes is not None else TopologyNode.objects.all()
    return queryset.filter(
        kind=NodeKind.BUSINESS_SERVICE,
        id__in=TopologyReachability.objects.filter(descendant=node).values("ancestor_id"),
    ).order_by("label")


def impacted_it_processes(node: TopologyNode, *, visible_nodes: QuerySet | None = None):
    """Return visible IT processes affected directly, transitively, or through their subprocesses."""
    queryset = visible_nodes if visible_nodes is not None else TopologyNode.objects.all()
    process_ids = set(
        queryset.filter(
            kind=NodeKind.IT_PROCESS,
            id__in=TopologyReachability.objects.filter(descendant=node).values("ancestor_id"),
        ).values_list("process_id", flat=True)
    )
    frontier = set(process_ids)
    while frontier:
        parents = set(
            ITProcess.objects.filter(pk__in=frontier, parent__isnull=False).values_list(
                "parent_id", flat=True
            )
        )
        parents -= process_ids
        process_ids.update(parents)
        frontier = parents
    return queryset.filter(kind=NodeKind.IT_PROCESS, process_id__in=process_ids).order_by("label")


def process_services(process: ITProcess, queryset: QuerySet | None = None):
    services = queryset if queryset is not None else Service.objects.all()
    return services.filter(
        topology_node__incoming_edges__source__process=process,
        topology_node__incoming_edges__relation=RelationKind.DEPENDS_ON,
    ).distinct()


@transaction.atomic
def set_process_services(
    process: ITProcess,
    services,
    *,
    editable_services: QuerySet | None = None,
) -> None:
    """Replace editable process-to-service edges while preserving relations outside the actor's scope."""
    requested_ids = {item.pk for item in services}
    editable_ids = (
        set(editable_services.values_list("pk", flat=True))
        if editable_services is not None
        else set(Service.objects.values_list("pk", flat=True))
    )
    if not requested_ids <= editable_ids:
        raise ValidationError(gettext("A linked service is outside the scope of your unit."))

    source = process.topology_node
    lock_closure()
    current = TopologyEdge.objects.filter(
        source=source,
        relation=RelationKind.DEPENDS_ON,
        target__service__isnull=False,
    )
    current_by_service = {edge.target.service_id: edge for edge in current.select_related("target__service")}
    removable_ids = (set(current_by_service) & editable_ids) - requested_ids
    with defer_topology_rebuild():
        if removable_ids:
            current.filter(target__service_id__in=removable_ids).delete()

    missing_ids = requested_ids - set(current_by_service)
    targets = TopologyNode.objects.filter(service_id__in=missing_ids).select_related("service")
    target_by_service = {item.service_id: item for item in targets}
    if set(target_by_service) != missing_ids:
        raise ValidationError(gettext("All selected services must have a topology node."))
    for service_id in missing_ids:
        TopologyEdge.objects.create(
            source=source,
            target=target_by_service[service_id],
            relation=RelationKind.DEPENDS_ON,
        )


def keep_hidden_managed_services(process: ITProcess, before, editable_services: QuerySet | None) -> None:
    """Restore managed-service links outside the actor's scope after a scoped replacement."""
    if editable_services is None:
        return
    editable_ids = set(editable_services.values_list("pk", flat=True))
    process.managed_services.add(*[item for item in before if item.pk not in editable_ids])


def dependency_matrix(
    visible_nodes: QuerySet | None = None,
    *,
    consumer_query: str = "",
    dependency_query: str = "",
    dependency_kind: str | list[str] = "",
    limit: int = 50,
) -> dict:
    """Build a bounded, accessible service-by-dependency traceability matrix."""
    nodes_queryset = visible_nodes if visible_nodes is not None else TopologyNode.objects.all()
    consumers = nodes_queryset
    if consumer_query:
        consumers = consumers.filter(label__icontains=consumer_query)
    services = list(consumers.filter(kind=NodeKind.BUSINESS_SERVICE).order_by("label")[:limit])
    processes = list(consumers.filter(kind=NodeKind.IT_PROCESS).order_by("label")[:limit])
    service_ids = [item.pk for item in services]
    process_ids = [item.pk for item in processes]
    dependency_ids = TopologyReachability.objects.filter(
        ancestor_id__in=[*service_ids, *process_ids],
        descendant__kind__in=[NodeKind.CI, NodeKind.CONTRACT],
    ).values("descendant_id")
    dependencies_queryset = nodes_queryset.filter(id__in=dependency_ids).filter(
        kind__in=[NodeKind.CI, NodeKind.CONTRACT]
    )
    if dependency_query:
        dependencies_queryset = dependencies_queryset.filter(label__icontains=dependency_query)
    from core.list_filters import filter_values

    kinds = filter_values({"kind": dependency_kind}, "kind", allowed=(NodeKind.CI, NodeKind.CONTRACT))
    if kinds:
        dependencies_queryset = dependencies_queryset.filter(kind__in=kinds)
    dependencies = list(dependencies_queryset.order_by("kind", "label")[:limit])
    pairs = set(
        TopologyReachability.objects.filter(
            ancestor_id__in=[*service_ids, *process_ids],
            descendant_id__in=[item.pk for item in dependencies],
        ).values_list("ancestor_id", "descendant_id")
    )
    return {
        "services": [
            {
                "node": service,
                "cells": [(service.pk, dependency.pk) in pairs for dependency in dependencies],
            }
            for service in services
        ],
        "processes": [
            {
                "node": process,
                "cells": [(process.pk, dependency.pk) in pairs for dependency in dependencies],
            }
            for process in processes
        ],
        "dependencies": dependencies,
        "truncated": len(services) >= limit or len(processes) >= limit or len(dependencies) >= limit,
    }
