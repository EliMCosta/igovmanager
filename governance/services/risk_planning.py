"""Read-only, actor-scoped guidance for the risk execution gate."""

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.translation import gettext

from governance import models as m
from governance.services import pdca, planning_access, planning_workspace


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
            }
        )
    from governance.services.planning_value import can_refer

    return {
        "state": state,
        "label": labels[state],
        "new": risk is None or risk._state.adding,
        "risk": risk,
        "rows": rows,
        "can_refer": bool(risk and not risk._state.adding and can_refer(actor, risk, "source_risk")),
    }
