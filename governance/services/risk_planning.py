"""Read-only, actor-scoped guidance for the risk execution gate."""

from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.issues import Issue
from governance import models as m
from governance.services import pdca, planning_access, planning_workspace

# ponytail: first entries per kind; the planning list holds the rest.
PATH_LIMIT = 5


def _period_label(period):
    return f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}"


def _provenance(risk, action_ids):
    """How each action covers the risk; an update in a period still under way is provisional."""
    result = {pk: [] for pk in action_ids}
    for pk in m.PlanningAction.objects.filter(pk__in=action_ids, governance_risks=risk).values_list(
        "pk", flat=True
    ):
        result[pk].append(gettext("linked directly on the action"))
    for pk in set(
        m.PlanningRisk.objects.filter(action_id__in=action_ids, linked_risk=risk).values_list(
            "action_id", flat=True
        )
    ):
        result[pk].append(gettext("via a plan risk"))
    updates = m.PlanningRiskUpdate.objects.filter(risk__action_id__in=action_ids, linked_risk=risk)
    for update in updates.select_related("period", "risk").order_by("period__period_start"):
        state = update.period.state
        label = (
            gettext("via monitoring update %(period)s")
            if state == "APPROVED"
            else gettext("via monitoring update %(period)s — cancelled period")
            if state == "CANCELLED"
            else gettext("via monitoring update %(period)s — provisional")
        )
        result[update.risk.action_id].append(label % {"period": _period_label(update.period)})
    return result


def _create_url(kind, revision, field, pk):
    url = reverse("management:planning-content-create", args=[kind, revision.pk])
    return url + "?" + urlencode({field: pk})


def _period_paths(user, risk, cycles):
    """Monitoring updates of plan risks with an action, in the latest started open period of each
    revision, that the user may record."""
    from governance.services.planning import can_update_monitoring_item

    paths, allowed, latest = [], {}, {}
    for period in (
        m.PlanningMonitoringPeriod.objects.filter(
            plan_revision__plan__cycle__in=cycles,
            state__in=["OPEN", "RETURNED"],
            period_start__lte=timezone.localdate(),
        )
        .exclude(plan_revision__plan__kind=m.ICTPlanKind.STRATEGIC)
        .order_by("-period_start")
        .only("pk", "plan_revision_id")
    ):
        latest.setdefault(period.plan_revision_id, period.pk)
    periods = m.PlanningMonitoringPeriod.objects.filter(pk__in=list(latest.values())[:PATH_LIMIT])
    for period in periods.select_related("plan_revision__plan__cycle").order_by("-period_start"):
        cycle = period.plan_revision.plan.cycle
        updates = {update.risk_id: update for update in period.risk_updates.all()}
        for planned in planning_workspace.monitoring_targets(period, "risk", user).filter(
            action__isnull=False
        ):
            update = updates.get(planned.pk)
            if update and update.linked_risk_id not in {None, risk.pk}:
                continue  # The update already reports another corporate risk.
            # One permission check per cycle, owner and action, not per plan risk.
            key = (cycle.pk, planned.owner_id, "update" if update else "create")
            if key not in allowed:
                allowed[key] = can_update_monitoring_item(user, cycle, owner_id=key[1], action=key[2])
            if not allowed[key]:
                continue
            url = (
                reverse("management:planning-monitoring-update-edit", args=[period.pk, "risk", update.pk])
                if update
                else reverse("management:planning-monitoring-update-create", args=[period.pk, "risk"])
            )
            query = {
                "target": planned.pk,
                "linked_risk": risk.pk,
                **planning_workspace.monitoring_context(period),
            }
            text = gettext(
                "Record this risk in the %(period)s monitoring update of plan risk %(code)s (%(plan)s)."
            ) % {
                "period": _period_label(period),
                "code": planned.code,
                "plan": period.plan_revision.plan.code,
            }
            paths.append(Issue(text, url=url + "?" + urlencode(query)))
            if len(paths) > PATH_LIMIT:
                return paths  # Enough to show the limit and the "more" link.
    return paths


def planning_paths(user, *, risk=None, baseline=None):
    """Where ``user`` can obtain planning coverage for a risk or a baseline, or whom to ask.

    Entries with a url are paths the user may follow. When there is none, an entry names the
    owners and team of the cycles that can act. Only cycles covering the subject's unit count.
    """
    from core.forms import person_label

    if not pdca.planning_enforced():
        return []
    unit_id = risk.unit_id if risk else baseline.program.unit_id
    covers = Q(scope=m.PlanningScope.INSTITUTIONAL)
    if unit_id:
        covers |= Q(covered_units=unit_id)
    cycles = m.PlanningCycle.objects.filter(covers)
    scoped = planning_access.scoped_planning_cycles(user).filter(pk__in=cycles.values("pk"))
    revisions = m.ICTPlanRevision.objects.filter(
        plan__cycle__in=cycles, state__in=["DRAFT", "RETURNED"]
    ).exclude(plan__kind=m.ICTPlanKind.STRATEGIC)
    if baseline:
        # A revision already committed to the baseline is listed among its references.
        revisions = revisions.exclude(pk__in=baseline.planning_commitments.values("plan_revision_id"))
    manages, editable = {}, []
    for revision in (
        revisions.filter(plan__cycle__in=scoped)
        .select_related("plan__cycle")
        .order_by("plan__code", "revision")
    ):
        cycle = revision.plan.cycle
        if cycle.pk not in manages:
            manages[cycle.pk] = planning_workspace.managers(user, cycle, action="create")
        if manages[cycle.pk]:
            editable.append(revision)
    paths = _period_paths(user, risk, scoped) if risk else []
    more = len(paths) > PATH_LIMIT or len(editable) > PATH_LIMIT
    paths = paths[:PATH_LIMIT]
    for revision in editable[:PATH_LIMIT]:
        names = {"plan": revision.plan.code, "revision": revision.revision}
        if risk:
            paths.append(
                Issue(
                    gettext("Add an action for this risk to %(plan)s, revision %(revision)s.") % names,
                    url=_create_url("action", revision, "governance_risks", risk.pk),
                )
            )
            paths.append(
                Issue(
                    gettext(
                        "Tie this risk to an existing action of %(plan)s, revision %(revision)s, through a plan risk."
                    )
                    % names,
                    url=_create_url("risk", revision, "linked_risk", risk.pk),
                )
            )
        else:
            paths.append(
                Issue(
                    gettext(
                        "Add a management commitment for this baseline to %(plan)s, revision %(revision)s."
                    )
                    % names,
                    url=_create_url("commitment", revision, "baseline", baseline.pk),
                )
            )
    if more:
        paths.append(Issue(gettext("See more options in planning."), url=reverse("management:planning-list")))
    if not paths:
        from core.models import CapabilityCode
        from work.permissions import eligible_users

        # Same contacts as the project planning gate: who holds planning management in the unit.
        managers = eligible_users(
            {str(unit_id)} if unit_id else set(), capability=CapabilityCode.PLANNING_MANAGE, action="update"
        ).exclude(pk=user.pk)[:PATH_LIMIT]
        names = ", ".join(person_label(manager) for manager in managers)
        paths.append(
            Issue(
                gettext("Ask a planning manager to do it: %(names)s.") % {"names": names}
                if names
                else gettext("Ask the unit's planning management to do it.")
            )
        )
    if risk:
        demand = planning_access.visible_demands(user).filter(source_risk=risk).first()
        if demand:
            paths.append(
                Issue(
                    gettext("View the demand registered from this risk (%(state)s).")
                    % {"state": demand.get_state_display()},
                    url=reverse("management:planning-value-detail", args=["needs", demand.pk]),
                )
            )
    return paths


def coverage(risk, actor):
    if not pdca.planning_enforced():
        return None
    actions = list(pdca.risk_actions(risk).select_related("plan_revision__plan__cycle"))
    authorized = any(pdca.action_authorized(action) for action in actions)
    state = "AUTHORIZED" if authorized else "UNAUTHORIZED" if actions else "UNLINKED"
    labels = {
        "AUTHORIZED": gettext("Authorized planning"),
        "UNAUTHORIZED": gettext("Linked planning without current authorization"),
        "UNLINKED": gettext("No planning link"),
    }
    rows = []
    provenance = _provenance(risk, [action.pk for action in actions]) if actions else {}
    visible_cycles = set(planning_access.scoped_planning_cycles(actor).values_list("pk", flat=True))
    for action in actions:
        revision = action.plan_revision
        cycle = revision.plan.cycle
        if (
            cycle.pk not in visible_cycles
            or not planning_workspace.visible(
                m.PlanningAction.objects.filter(pk=action.pk), actor, cycle
            ).exists()
        ):
            continue
        # A restricted annex must not be exposed through its action.
        if (
            action.annex_id
            and not planning_workspace.visible(
                m.PlanningAnnex.objects.filter(pk=action.annex_id), actor, cycle
            ).exists()
        ):
            continue
        url = planning_workspace.cycle_url(cycle, "plan", revision=revision, section="actions")
        reason = pdca.authorization_reason(action)
        editable = planning_workspace.managers(actor, cycle)
        try:
            planning_access.editable(revision)
        except ValidationError:
            editable = False
        rows.append(
            {
                "title": str(action),
                "reason": reason,
                "url": url + "#item-" + str(action.pk),
                "edit_url": reverse(
                    "management:planning-content-edit", args=["action", revision.pk, action.pk]
                )
                if editable
                else None,
                # Reading the workspace is safe even when the actor cannot edit the action.
                "resolution_url": reason.url if reason and editable else url,
                "provenance": provenance[action.pk],
            }
        )
    from governance.services.planning_value import can_refer

    new = risk is None or risk._state.adding
    # An accepted risk is not treated, so the gate does not apply (as in risk_next_action).
    accepted = not new and risk.response == m.RiskResponse.ACCEPT
    return {
        "state": state,
        "label": labels[state],
        "new": new,
        "accepted": accepted,
        "risk": risk,
        "rows": rows,
        "paths": planning_paths(actor, risk=risk) if state == "UNLINKED" and not new and not accepted else [],
        "can_refer": bool(not new and can_refer(actor, risk, "source_risk")),
    }
