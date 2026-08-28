from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from django.db.models import Case, Count, DateField, Exists, OuterRef, Prefetch, Q, Subquery, When
from django.utils import timezone

from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    active_unit_scope_id,
    globally_scoped,
    permitted_unit_ids,
)
from governance.models import (
    ICTObjectiveDefinitionOrigin,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ObjectiveStatus,
    PlanningVisibility,
)
from governance.services.planning import can_view_cycle, scoped_planning_cycles


def _definition_queryset(user):
    cycles = list(scoped_planning_cycles(user))
    cycle_ids = {cycle.pk for cycle in cycles}
    restricted_cycle_ids = {cycle.pk for cycle in cycles if can_view_cycle(user, cycle, restricted=True)}
    queryset = (
        ICTStrategicObjectiveVersion.objects.filter(
            Q(origin=ICTObjectiveDefinitionOrigin.LEGACY) | Q(plan_revision__plan__cycle_id__in=cycle_ids)
        )
        .select_related(
            "owner",
            "plan_revision__plan__cycle",
            "theme",
        )
        .prefetch_related("services", "processes")
    )
    if restricted_cycle_ids:
        queryset = queryset.filter(
            ~Q(visibility=PlanningVisibility.RESTRICTED)
            | Q(plan_revision__plan__cycle_id__in=restricted_cycle_ids)
            | Q(origin=ICTObjectiveDefinitionOrigin.LEGACY)
        )
    else:
        queryset = queryset.exclude(
            origin=ICTObjectiveDefinitionOrigin.PLANNING,
            visibility=PlanningVisibility.RESTRICTED,
        )
    return queryset


def resolve_objective_definition(
    objective: ICTStrategicObjective,
    *,
    today: date | None = None,
) -> ICTStrategicObjective:
    today = today or timezone.localdate()
    definitions = list(getattr(objective, "_visible_definitions", objective.versions.all()))
    planning = [
        item
        for item in definitions
        if item.origin == ICTObjectiveDefinitionOrigin.PLANNING
        and item.plan_revision.state in {ICTPlanRevisionState.APPROVED, ICTPlanRevisionState.SUPERSEDED}
    ]
    active = [item for item in planning if item.start_date <= today <= item.target_date]
    ended = [item for item in planning if item.target_date < today]
    upcoming = [item for item in planning if item.start_date > today]
    legacy = next(
        (item for item in definitions if item.origin == ICTObjectiveDefinitionOrigin.LEGACY),
        None,
    )

    if active:
        current = max(
            active,
            key=lambda item: (
                item.start_date,
                item.plan_revision.approved_at or item.updated_at,
            ),
        )
        state = "CURRENT"
    elif ended:
        current = max(
            ended,
            key=lambda item: (
                item.target_date,
                item.plan_revision.approved_at or item.updated_at,
            ),
        )
        state = "ENDED"
    elif legacy:
        current = legacy
        state = "UNPLANNED"
    else:
        current = None
        state = "UPCOMING" if upcoming else "DRAFT"

    objective.resolved_definition = current
    objective._definition_resolved = True
    objective.next_definition = min(upcoming, key=lambda item: item.start_date) if upcoming else None
    if objective.next_definition == current:
        objective.next_definition = None
    objective.display_definition = current or objective.next_definition
    objective.definition_state = state
    objective.definition_history = sorted(
        [item for item in planning if item.start_date <= today],
        key=lambda item: (item.start_date, item.created_at),
        reverse=True,
    )
    return objective


def objective_catalog(
    user,
    *,
    identities: Iterable[ICTStrategicObjective] | None = None,
    today: date | None = None,
) -> list[ICTStrategicObjective]:
    queryset = ICTStrategicObjective.objects.select_related("unit", "last_monitoring_period")
    selected_unit_id = active_unit_scope_id(user)
    if selected_unit_id:
        queryset = queryset.filter(unit_id=selected_unit_id)
    if identities is not None:
        ids = [item.pk for item in identities]
        queryset = queryset.filter(pk__in=ids)
    if not queryset.exists():
        return []
    queryset = queryset.prefetch_related(
        Prefetch(
            "versions",
            queryset=_definition_queryset(user),
            to_attr="_visible_definitions",
        )
    )

    global_access = globally_scoped(user, GOVERNANCE_READ_CAPABILITIES)
    unit_ids = permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    result = []
    for objective in queryset:
        definitions = objective._visible_definitions
        unit_visible = global_access or objective.unit_id is None or str(objective.unit_id) in unit_ids
        planning_visible = any(item.origin == ICTObjectiveDefinitionOrigin.PLANNING for item in definitions)
        legacy_visible = unit_visible and any(
            item.origin == ICTObjectiveDefinitionOrigin.LEGACY for item in definitions
        )
        if not planning_visible and not legacy_visible:
            continue
        resolved = resolve_objective_definition(objective, today=today)
        if resolved.resolved_definition is not None or resolved.next_definition is not None:
            result.append(resolved)
    return sorted(
        result,
        key=lambda item: (
            item.status,
            item.target_date or date.max,
            item.code,
        ),
    )


def objective_for_user(user, pk) -> ICTStrategicObjective | None:
    return next(
        (item for item in objective_catalog(user) if item.pk == pk),
        None,
    )


def objective_dashboard_summary(
    user,
    *,
    selected_unit=None,
    today: date | None = None,
    limit: int = 12,
) -> dict:
    """Return objective metrics and only the bounded records needed by the dashboard."""
    today = today or timezone.localdate()
    identities = ICTStrategicObjective.objects.all()
    if selected_unit is not None:
        identities = identities.filter(unit=selected_unit)
    if not identities.exists():
        return {"counts": {}, "open": 0, "attention": 0, "items": []}

    visible = _definition_queryset(user)
    planning_states = [
        ICTPlanRevisionState.APPROVED,
        ICTPlanRevisionState.SUPERSEDED,
    ]
    active = visible.filter(
        objective_id=OuterRef("pk"),
        origin=ICTObjectiveDefinitionOrigin.PLANNING,
        plan_revision__state__in=planning_states,
        start_date__lte=today,
        target_date__gte=today,
    ).order_by("-start_date", "-plan_revision__approved_at")
    ended = visible.filter(
        objective_id=OuterRef("pk"),
        origin=ICTObjectiveDefinitionOrigin.PLANNING,
        plan_revision__state__in=planning_states,
        target_date__lt=today,
    )
    legacy = visible.filter(
        objective_id=OuterRef("pk"),
        origin=ICTObjectiveDefinitionOrigin.LEGACY,
    ).order_by("created_at")

    global_access = globally_scoped(user, GOVERNANCE_READ_CAPABILITIES)
    unit_ids = permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    legacy_scope = Q(unit__isnull=True) | Q(unit_id__in=unit_ids)
    if global_access:
        legacy_scope = Q()

    identities = (
        identities.annotate(
            _has_active=Exists(active),
            _has_ended=Exists(ended),
            _has_legacy=Exists(legacy),
        )
        .filter(Q(_has_active=True) | (Q(_has_legacy=True, _has_ended=False) & legacy_scope))
        .annotate(
            _current_target=Case(
                When(_has_active=True, then=Subquery(active.values("target_date")[:1])),
                When(
                    _has_legacy=True,
                    _has_ended=False,
                    then=Subquery(legacy.values("target_date")[:1]),
                ),
                output_field=DateField(),
            )
        )
    )

    counts = dict(identities.order_by().values_list("status").annotate(total=Count("pk")))
    open_identities = identities.exclude(status__in=[ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED])
    attention = open_identities.filter(Q(status=ObjectiveStatus.AT_RISK) | Q(_current_target__lt=today))
    selected = list(
        attention.select_related("unit", "last_monitoring_period").order_by("_current_target", "code")[:limit]
    )
    if selected:
        definitions = list(visible.filter(objective_id__in=[item.pk for item in selected]))
        by_objective: dict[object, list[ICTStrategicObjectiveVersion]] = {}
        for definition in definitions:
            by_objective.setdefault(definition.objective_id, []).append(definition)
        for objective in selected:
            objective._visible_definitions = by_objective.get(objective.pk, [])
            resolve_objective_definition(objective, today=today)

    return {
        "counts": counts,
        "open": open_identities.count(),
        "attention": attention.count(),
        "items": selected,
    }
