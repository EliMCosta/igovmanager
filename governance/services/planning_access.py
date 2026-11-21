"""Planning cycle access and visibility: who may see or act on a cycle and its records."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext

from core.models import CapabilityCode, OrganizationUnit
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from core.unit_scope import active_unit_scope
from governance.models import (
    PlanningAction,
    PlanningCycle,
    PlanningDemand,
    PlanningNeed,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedState,
    PlanningScope,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningVisibility,
)
from governance.services.architecture import require_module


def _planning_action(capability: str) -> str:
    return {
        "manage": "update",
        "contribute": "create",
        "approve": "approve",
        "monitor": "update",
    }.get(str(capability).rsplit(".", 1)[-1], "read")


def _has_planning_capability(
    user,
    capability: str,
    *,
    unit_id=None,
    action: str | None = None,
) -> bool:
    return has_action_capability(
        user,
        capability,
        action or _planning_action(capability),
        unit_id=None if unit_id is None else str(unit_id),
    )


def _visible(queryset, *, public: bool, restricted: bool = True):
    if public:
        return queryset.filter(visibility=PlanningVisibility.PUBLIC)
    if not restricted:
        return queryset.exclude(visibility=PlanningVisibility.RESTRICTED)
    return queryset


def visible_demands(actor):
    rows = scope_queryset(PlanningDemand.objects.all(), actor, capability=CapabilityCode.PLANNING_MANAGE)
    contributed = scope_queryset(
        PlanningDemand.objects.filter(Q(owner=actor) | Q(requester=actor)),
        actor,
        capability=CapabilityCode.PLANNING_CONTRIBUTE,
    )
    rows = PlanningDemand.objects.filter(Q(pk__in=rows) | Q(pk__in=contributed))
    return rows.filter(~Q(visibility="RESTRICTED") | Q(owner=actor) | Q(requester=actor))


def awaiting_triage(demands):
    """Demands waiting for triage: open and never routed (planned or closed ones await nothing)."""
    return demands.filter(triage="PENDING", state="OPEN")


def covered_needs(revision):
    """Needs met by a plan action or a personnel action of the revision."""
    return PlanningNeed.objects.filter(
        Q(planning_actions__plan_revision=revision) | Q(planning_personnel_actions__plan_revision=revision)
    ).values("pk")


def cycle_unit_ids(cycle: PlanningCycle) -> set[str]:
    if cycle.scope == PlanningScope.INSTITUTIONAL:
        return set()
    return {str(pk) for pk in cycle.covered_units.values_list("pk", flat=True)}


def _has_cycle_capability(
    user,
    cycle: PlanningCycle,
    capability: str,
    *,
    action: str | None = None,
) -> bool:
    if not user.is_authenticated:
        return False
    if cycle.scope == PlanningScope.INSTITUTIONAL:
        return _has_planning_capability(user, capability, unit_id="", action=action)
    unit_ids = cycle_unit_ids(cycle)
    return bool(unit_ids) and all(
        _has_planning_capability(user, capability, unit_id=unit_id, action=action) for unit_id in unit_ids
    )


def _is_cycle_team_member(user, cycle: PlanningCycle) -> bool:
    return PlanningTeamMember.objects.filter(cycle=cycle, user=user, active=True).exists()


def can_view_cycle(user, cycle: PlanningCycle, *, restricted: bool = False) -> bool:
    if not user.is_authenticated:
        return False
    if restricted:
        return bool(
            any(
                has_action_capability(user, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
            )
            and (
                _is_cycle_team_member(user, cycle)
                or cycle.preparation_body.members.filter(pk=user.pk).exists()
                or cycle.inventory_body.members.filter(pk=user.pk).exists()
                or cycle.final_body.members.filter(pk=user.pk).exists()
                or user.pk
                in {
                    cycle.preparation_body.chair_id,
                    cycle.inventory_body.chair_id,
                    cycle.final_body.chair_id,
                }
            )
        )
    if _is_cycle_team_member(user, cycle) and any(
        has_action_capability(user, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
    ):
        return True
    if globally_scoped(user, GOVERNANCE_READ_CAPABILITIES):
        return True
    visible_units = permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    if cycle.scope == PlanningScope.INSTITUTIONAL:
        return bool(visible_units)
    return bool(visible_units.intersection(cycle_unit_ids(cycle)))


def hidden_action_ids(user) -> set:
    """Restricted plan actions whose code and title the user may not read: shown as "Restricted".

    Restricted content of a cycle needs restricted access to that cycle; balances stay visible.
    """
    restricted = PlanningAction.objects.filter(visibility=PlanningVisibility.RESTRICTED)
    cycles = PlanningCycle.objects.filter(pk__in=restricted.values("plan_revision__plan__cycle_id"))
    readable = [cycle.pk for cycle in cycles if user and can_view_cycle(user, cycle, restricted=True)]
    return set(restricted.exclude(plan_revision__plan__cycle_id__in=readable).values_list("pk", flat=True))


def scoped_planning_cycles(user):
    if not user.is_authenticated:
        return planning_cycles_for_units(user, set(), None)
    if not any(
        has_action_capability(user, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
    ):
        return PlanningCycle.objects.none()
    unit_ids = (
        None
        if globally_scoped(user, GOVERNANCE_READ_CAPABILITIES)
        else permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    )
    return planning_cycles_for_units(user, unit_ids, active_unit_scope(user))


def planning_cycles_for_units(user, unit_ids, scope):
    queryset = PlanningCycle.objects.select_related(
        "template", "owner", "preparation_body", "inventory_body", "final_body", "current_foundation"
    ).prefetch_related("covered_units", "team_memberships__user")
    if not user.is_authenticated:
        return queryset.none()
    if not any(
        has_action_capability(user, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
    ):
        return queryset.none()
    if unit_ids is None:
        authorized = queryset
    else:
        authorization = Q(team_memberships__user=user, team_memberships__active=True)
        if unit_ids:
            authorization |= Q(scope=PlanningScope.INSTITUTIONAL) | Q(covered_units__id__in=unit_ids)
        authorized = queryset.filter(authorization).distinct()
    if scope is not None and scope.unit_ids is not None:
        # Organization-wide cycles frame every unit's plans, so they stay beside the selected units' cycles.
        authorized = authorized.filter(
            Q(scope=PlanningScope.INSTITUTIONAL) | Q(covered_units__id__in=scope.unit_ids)
        ).distinct()
    return authorized


def _planning_cycle_visibility_ids(user) -> tuple[set, set]:
    cycles = list(scoped_planning_cycles(user))
    visible_ids = {cycle.pk for cycle in cycles}
    restricted_ids = {cycle.pk for cycle in cycles if can_view_cycle(user, cycle, restricted=True)}
    return visible_ids, restricted_ids


def visible_indicator_commitments(queryset, user):
    cycle_ids, restricted_cycle_ids = _planning_cycle_visibility_ids(user)
    return queryset.filter(plan_revision__plan__cycle_id__in=cycle_ids).filter(
        Q(
            visibility__in=[
                PlanningVisibility.PUBLIC,
                PlanningVisibility.INTERNAL,
            ]
        )
        | Q(
            visibility=PlanningVisibility.RESTRICTED,
            plan_revision__plan__cycle_id__in=restricted_cycle_ids,
        )
    )


def visible_indicator_measurements(queryset, user):
    if not user.is_authenticated:
        return queryset.none()
    if not any(
        has_action_capability(user, capability, "read")
        for capability in (
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
        )
    ):
        return queryset.none()
    visible_unit_ids = (
        None
        if globally_scoped(user, GOVERNANCE_READ_CAPABILITIES)
        else permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    )
    return visible_indicator_measurements_for_units(queryset, user, visible_unit_ids)


def visible_indicator_measurements_for_units(queryset, user, visible_unit_ids: set[str] | None):
    if not user.is_authenticated:
        return queryset.none()
    if not any(
        has_action_capability(user, capability, "read")
        for capability in (
            CapabilityCode.INDICATORS_MANAGE,
            CapabilityCode.INDICATORS_REVIEW,
        )
    ):
        return queryset.none()
    source_cycle = "source_monitoring_period__plan_revision__plan__cycle"
    if visible_unit_ids is None:
        visible_cycle = Q(source_monitoring_period__isnull=False)
    else:
        visible_cycle = Q(
            **{
                f"{source_cycle}__team_memberships__user": user,
                f"{source_cycle}__team_memberships__active": True,
            }
        )
        if visible_unit_ids:
            visible_cycle |= Q(**{f"{source_cycle}__scope": PlanningScope.INSTITUTIONAL})
            visible_cycle |= Q(**{f"{source_cycle}__covered_units__id__in": visible_unit_ids})

    restricted_cycle = (
        Q(
            **{
                f"{source_cycle}__team_memberships__user": user,
                f"{source_cycle}__team_memberships__active": True,
            }
        )
        | Q(**{f"{source_cycle}__preparation_body__members": user})
        | Q(**{f"{source_cycle}__inventory_body__members": user})
        | Q(**{f"{source_cycle}__final_body__members": user})
        | Q(**{f"{source_cycle}__preparation_body__chair": user})
        | Q(**{f"{source_cycle}__inventory_body__chair": user})
        | Q(**{f"{source_cycle}__final_body__chair": user})
    )

    return queryset.filter(
        Q(source_monitoring_period__isnull=True)
        | (
            visible_cycle
            & Q(planning_links__period_id=F("source_monitoring_period_id"))
            & (
                Q(
                    planning_links__commitment__visibility__in=[
                        PlanningVisibility.PUBLIC,
                        PlanningVisibility.INTERNAL,
                    ]
                )
                | (
                    Q(planning_links__commitment__visibility=(PlanningVisibility.RESTRICTED))
                    & restricted_cycle
                )
            )
        )
    ).distinct()


def ensure_cycle_manager(user, cycle: PlanningCycle, *, action: str = "update") -> None:
    if not _has_cycle_capability(
        user,
        cycle,
        CapabilityCode.PLANNING_MANAGE,
        action=action,
    ):
        raise PermissionDenied(gettext("You cannot elaborate planning in this scope."))
    if user.pk != cycle.owner_id and not _is_cycle_team_member(user, cycle):
        raise PermissionDenied(gettext("You're not part of the team of this cycle."))


def covering_cycles(unit_ids):
    """Active cycles that cover any of the units; organization-wide cycles cover every unit."""
    return (
        PlanningCycle.objects.filter(active=True)
        .filter(
            Q(scope=PlanningScope.INSTITUTIONAL) | Q(covered_units__in=[unit for unit in unit_ids if unit])
        )
        .distinct()
        .order_by("code")
    )


def cycle_managers(cycles, *, action: str = "update") -> list:
    """Active people who pass ``ensure_cycle_manager`` for one of the cycles, by name."""
    from django.contrib.auth import get_user_model

    from core.people import people

    users = {}
    for cycle in cycles:
        candidates = people(
            get_user_model().objects.filter(
                Q(pk=cycle.owner_id)
                | Q(planning_team_memberships__cycle=cycle, planning_team_memberships__active=True),
                is_active=True,
            )
        ).distinct()
        for user in candidates:
            if user.pk not in users and _has_cycle_capability(
                user, cycle, CapabilityCode.PLANNING_MANAGE, action=action
            ):
                users[user.pk] = user
    return sorted(users.values(), key=lambda user: (user.get_full_name() or user.get_username()).lower())


def ensure_need_contributor(user, campaign: PlanningNeedCampaign, unit: OrganizationUnit) -> None:
    cycle = campaign.foundation.cycle
    if cycle.scope == PlanningScope.SELECTED_UNITS and not cycle.covered_units.filter(pk=unit.pk).exists():
        raise PermissionDenied(gettext("The unit is not covered by the cycle."))
    if not _has_planning_capability(user, CapabilityCode.PLANNING_CONTRIBUTE, unit_id=unit.pk):
        raise PermissionDenied(gettext("You can't contribute for this unit."))
    authorized = campaign.foundation.cycle.team_memberships.filter(
        user=user,
        active=True,
        role__in={PlanningTeamRole.COORDINATOR, PlanningTeamRole.COLLABORATOR},
    ).filter(Q(unit__isnull=True) | Q(unit=unit))
    if not authorized.exists():
        raise PermissionDenied(gettext("You're not authorized as a contributor in this cycle."))


def team(actor, revision, *, consolidate=False, action="update"):
    require_module("planning-cycles")
    cycle = revision.plan.cycle
    membership = cycle.team_memberships.filter(user=actor, active=True)
    if not membership.exists() or not can_view_cycle(actor, cycle, restricted=True):
        raise PermissionDenied(gettext("Only the formal cycle team can prepare solution assessments."))
    if consolidate:
        if not membership.filter(role="COORDINATOR").exists():
            raise PermissionDenied(gettext("Only cycle coordination can consolidate the assessment."))
        ensure_cycle_manager(actor, cycle, action="execute")
    elif not (
        _has_cycle_capability(actor, cycle, CapabilityCode.PLANNING_MANAGE, action=action)
        or _has_cycle_contributor_capability(actor, cycle, action=action, institutional_unit_id="")
    ):
        raise PermissionDenied


def editable(revision):
    # A final revision cannot be returned or revised: say so instead (R7-PLAN-05).
    if revision.state == "SUPERSEDED":
        raise ValidationError(gettext("This revision is superseded and can no longer be edited."))
    if revision.state == "DISCARDED":
        raise ValidationError(gettext("This revision was discarded and can no longer be edited."))
    if revision.state not in {"DRAFT", "RETURNED"}:
        raise ValidationError(gettext("Return or revise the plan before editing its technical evidence."))


def ensure_need_campaign_collecting(campaign: PlanningNeedCampaign, *, need=None) -> None:
    if (
        need is not None
        and need.state == PlanningNeedState.RETURNED
        and need.submitted_at
        and campaign.state in {PlanningNeedCampaignState.OPEN, PlanningNeedCampaignState.CLOSED}
    ):
        return
    if campaign.state != PlanningNeedCampaignState.OPEN:
        raise ValidationError(gettext("The campaign is not open."))
    if not (campaign.starts_on <= timezone.localdate() <= campaign.ends_on):
        raise ValidationError(gettext("The deadline for contributing to this campaign is closed."))


def _planning_cycle_link(cycle_id, tab: str, revision=None, foundation=None) -> str:
    from governance.services.planning_workspace import cycle_url

    section = tab if tab in {"strategy", "actions", "resources", "approvals"} else None
    return cycle_url(
        cycle_id, "plan" if section else tab, revision=revision, section=section, foundation=foundation
    )


def _has_cycle_contributor_capability(
    user,
    cycle: PlanningCycle,
    *,
    action: str = "create",
    institutional_unit_id: str | None = None,
) -> bool:
    if not user.is_authenticated:
        return False
    if cycle.scope == PlanningScope.INSTITUTIONAL:
        return _has_planning_capability(
            user,
            CapabilityCode.PLANNING_CONTRIBUTE,
            unit_id=institutional_unit_id,
            action=action,
        )
    return any(
        _has_planning_capability(
            user,
            CapabilityCode.PLANNING_CONTRIBUTE,
            unit_id=unit_id,
            action=action,
        )
        for unit_id in cycle_unit_ids(cycle)
    )
