"""Operational project links, independent of approved planning documents."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

from governance.models import ICTObjectiveAlignment, ICTPlan, PlanningAction, PlanningScope
from governance.services.planning_access import (
    can_view_cycle,
    ensure_cycle_manager,
    scoped_planning_cycles,
    visible_indicator_commitments,
)
from work.models import ManagementPortfolio, PlanningActionProjectLink, Project
from work.permissions import can_view_project_summary, project_queryset_for_user
from work.project_services import lock_graph
from work.services import _project_activity, create_project


def action_for_user(user, pk, *, edit=False):
    action = get_object_or_404(
        PlanningAction.objects.select_related(
            "plan_revision__plan__cycle",
            "goal__strategic_objective",
            "operational_objective__tactical_objective__strategic_objective",
            "owner",
        ),
        pk=pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(user),
    )
    cycle = action.plan_revision.plan.cycle
    if action.visibility == "RESTRICTED" and not can_view_cycle(user, cycle, restricted=True):
        raise PermissionDenied(gettext("The action is restricted."))
    if edit:
        ensure_cycle_manager(user, cycle)
        if action.plan_revision.state not in {"DRAFT", "RETURNED", "APPROVED"}:
            raise ValidationError(gettext("Manage the projects in the review in preparation or approved."))
    return action


def eligible_projects(action, user):
    from work.catalog_links import module_enabled

    if not module_enabled("projects"):
        return Project.objects.none()
    projects = project_queryset_for_user(user)
    if action.plan_revision.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
        projects = projects.filter(unit__in=action.plan_revision.plan.cycle.covered_units.all())
    return projects


@transaction.atomic
def link_project(*, actor, action, project, remove=False):
    lock_graph()
    action = PlanningAction.objects.select_for_update().get(pk=action.pk)
    action = action_for_user(actor, action.pk, edit=True)
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_view_project_summary(actor, project) or not (
        eligible_projects(action, actor).filter(pk=project.pk).exists()
        or (remove and project_references(action, actor).filter(pk=project.pk).exists())
    ):
        raise PermissionDenied(gettext("The project is outside its access or the scope of the cycle."))
    if remove:
        changed, _ = PlanningActionProjectLink.objects.filter(action=action, project=project).delete()
    else:
        from governance.services.planning_solutions import execution_scope_snapshot

        snapshot = execution_scope_snapshot(action, project)
        link, changed = PlanningActionProjectLink.objects.get_or_create(
            action=action, project=project, defaults={"created_by": actor, "scope_snapshot": snapshot}
        )
        if changed:
            from django.utils import timezone
            from django.utils.text import format_lazy

            from core.localization import localized_date
            from core.review import notify

            # The project manager waits on this link to start the project (PLAN-06); a window still
            # ahead does not cover the start yet (R4-PLAN-04).
            notify(
                project.manager,
                key=f"planning-project-link:{link.pk}",
                title=format_lazy(
                    gettext_lazy("Project linked to the IT plan: {value0}"), value0=str(project)
                ),
                message=format_lazy(
                    gettext_lazy("Linked to plan action {action}; execution starts on {start}."),
                    action=action.code,
                    start=localized_date(action.planned_start),
                )
                if action.planned_start > timezone.localdate()
                else format_lazy(
                    gettext_lazy("Plan action {value0} now covers the project."), value0=action.code
                ),
                link=reverse("management:project-detail", args=[project.pk]),
                actor=actor,
            )
        elif link.scope_snapshot != snapshot:
            link.scope_snapshot = snapshot
            link.save(update_fields=["scope_snapshot", "updated_at"])
            changed = True
    if changed:
        _project_activity(
            project,
            actor,
            "PLANNING_UNLINKED" if remove else "PLANNING_LINKED",
            gettext_lazy("Planning link removed.") if remove else gettext_lazy("Planning link created."),
            metadata={"action_id": str(action.pk)},
        )
        from core.review import record_transition

        record_transition(
            action,
            actor,
            "PLANNING_PROJECT_UNLINK" if remove else "PLANNING_PROJECT_LINK",
            metadata={"project_id": str(project.pk)},
        )
    if changed and not remove:
        from governance.services.risk_planning import settle_coverage_requests

        settle_coverage_requests()
    return project


@transaction.atomic
def create_linked_project(*, actor, action, **values):
    action = action_for_user(actor, action.pk, edit=True)
    project = create_project(actor=actor, **values)
    link_project(actor=actor, action=action, project=project)
    return project


def project_references(action, user):
    from work.catalog_links import module_enabled

    if not module_enabled("projects"):
        return Project.objects.none()
    return Project.objects.filter(
        planning_action_links__action=action, pk__in=project_queryset_for_user(user).values("pk")
    )


def linked_actions(project, user):
    """Current plan actions the project executes that the user may read; ``url`` set when it may open them."""
    actions = [
        link.action
        for link in current_action_links(project.planning_action_links).select_related(
            "action__goal__strategic_objective",
            "action__operational_objective__tactical_objective__strategic_objective",
            "action__plan_revision__plan__cycle",
        )
        if link.action.visibility != "RESTRICTED"
        or can_view_cycle(user, link.action.plan_revision.plan.cycle, restricted=True)
    ]
    scoped = set(
        scoped_planning_cycles(user)
        .filter(pk__in=[action.plan_revision.plan.cycle_id for action in actions])
        .values_list("pk", flat=True)
    )
    for action in actions:
        action.url = (
            reverse("management:planning-action-projects", args=[action.pk])
            if action.plan_revision.plan.cycle_id in scoped
            else ""
        )
    return actions


def supported_key_results(project, user):
    """Plan key results the project pursues through its linked actions (initiative -> key result)."""
    rows = {}
    for action in linked_actions(project, user):
        commitments = visible_indicator_commitments(action.served_key_results(), user).select_related(
            "indicator", "plan_revision"
        )
        for commitment in commitments:
            row = rows.setdefault(
                commitment.pk,
                {"commitment": commitment, "summary": commitment.key_result(user=user), "actions": []},
            )
            row["actions"].append(action)
    return list(rows.values())


def earlier_start_actions(project, user):
    """In-force actions linked to a planned project that only wait for their planned start (R3-PLAN-06).

    Whoever may start the project can ask the cycle coordination to bring such a start forward.
    """
    from django.utils import timezone

    from governance.services.pdca import action_authorized
    from governance.services.planning_workspace import cycle_url
    from work.models import ProjectStatus
    from work.permissions import can_manage_project

    if project.status != ProjectStatus.PLANNED or not can_manage_project(user, project, action="execute"):
        return []
    today = timezone.localdate()
    actions = [
        link.action
        for link in current_action_links(project.planning_action_links).select_related(
            "action__plan_revision__plan__cycle__owner"
        )
        if today < link.action.planned_start
        and action_authorized(link.action, on_date=link.action.planned_start)
    ]
    from core.models import Notification

    for action in actions:
        # Where the coordination brings the start forward: the plan's overview offers a new revision, the
        # strategic plan's first when its authorizing action starts later still (R6-PLAN-04).
        macro = action.strategic_action
        plan = (
            macro.plan_revision.plan
            if macro is not None and today < macro.planned_start
            else action.plan_revision.plan
        )
        action.plan_url = cycle_url(plan.cycle, "overview", plan=plan)
        # Asked already: the approved revision that answers it replaces this action (R4-PLAN-04).
        action.earlier_start_request = (
            Notification.objects.filter(dedup_key=_earlier_start_key(action, project))
            .select_related("recipient")
            .first()
        )
    return actions


def _earlier_start_key(action, project):
    return f"planning-earlier-start:{action.pk}:{project.pk}"


def earlier_start_notices(revision, user, cycle):
    """In a plan draft, the earlier starts asked of its actions' versions in force that it has not moved yet,
    each leading to the action's form (R11-PLAN-03). Notices, not submission issues; an approved revision
    answers the request (``_announce_action_windows``) and its draft copies no longer descend from that
    version. Opening the request marks it read, so its read state does not count."""
    from uuid import UUID

    from django.utils import timezone

    from core.issues import Issue
    from core.localization import localized_date
    from core.models import Notification
    from governance.services.planning_workspace import visible
    from work.permissions import project_queryset_for_user

    drafts = {
        f"{PlanningAction._meta.label_lower}:{action.predecessor_action_id}": action
        for action in visible(
            PlanningAction.objects.filter(
                plan_revision=revision, predecessor_action__isnull=False
            ).select_related("predecessor_action"),
            user,
            cycle,
        )
        if action.planned_start >= action.predecessor_action.planned_start
    }
    requests = list(
        Notification.objects.filter(
            about__in=drafts, dedup_key__startswith="planning-earlier-start:"
        ).order_by("created_at")
    )
    projects = Project.objects.in_bulk([request.dedup_key.rsplit(":", 1)[1] for request in requests])
    visible_projects = set(
        project_queryset_for_user(user)
        .filter(pk__in=[project.pk for project in projects.values()])
        .values_list("pk", flat=True)
    )
    notices = []
    for request in requests:
        action = drafts[request.about]
        project = projects.get(UUID(request.dedup_key.rsplit(":", 1)[1]))
        if project is None:
            continue
        notice = Issue(
            # The date the request was made, not a start asked for; no requester is kept, the project is
            # named instead — only to a reader who may see it (R12-PLAN-03, R12 review).
            (
                gettext(
                    "Earlier start of %(code)s requested on %(date)s for project %(project)s: move its planned start."
                )
                if project.pk in visible_projects
                else gettext("Earlier start of %(code)s requested on %(date)s: move its planned start.")
            )
            % {
                "code": action.code,
                "date": localized_date(timezone.localdate(request.created_at)),
                "project": project.code,
            },
            url=reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        )
        notice.action_id = action.pk
        notices.append(notice)
    return notices


def request_earlier_start(*, actor, project, action, reason=""):
    """Ask the cycle coordination to bring forward the start of an action a project waits for."""
    from django.utils import timezone
    from django.utils.text import format_lazy

    from core.forms import person_label
    from core.localization import localized_date
    from core.review import notify

    action = next((item for item in earlier_start_actions(project, actor) if item == action), None)
    if action is None:
        raise PermissionDenied(gettext("This project does not wait for that action's start."))
    cycle = action.plan_revision.plan.cycle
    if cycle.owner_id == actor.pk:
        # No one to ask (a notice to oneself is dropped): the coordinator revises the plan instead.
        raise PermissionDenied(
            gettext("You coordinate this cycle: bring the start forward in a revision of the plan.")
        )
    if action.earlier_start_request:
        raise PermissionDenied(
            gettext("Earlier start already requested on %(date)s from %(person)s.")
            % {
                "date": localized_date(timezone.localdate(action.earlier_start_request.created_at)),
                "person": person_label(action.earlier_start_request.recipient),
            }
        )
    reason = reason.strip()[:500]
    macro = action.strategic_action
    # Bringing the start forward takes a revision of the plan (R4-PLAN-04); a tactical start before its
    # strategic action's breaks the authorization (R5-PLAN-03), so the strategic plan goes first and
    # plan_url leads there (R6-PLAN-04).
    if macro is not None and timezone.localdate() < macro.planned_start:
        message = format_lazy(
            gettext_lazy(
                "{person} asks to bring the planned start ({start}) forward. Open drafts of the strategic plan "
                "({action} starts on {action_start}) and of the tactical plan, approve the strategic one first, "
                "then the tactical one, changing the planned starts. {reason}"
            ),
            person=person_label(actor),
            start=localized_date(action.planned_start),
            action=macro.code,
            action_start=localized_date(macro.planned_start),
            reason=reason,
        )
    else:
        message = format_lazy(
            gettext_lazy(
                "{person} asks to bring the planned start ({start}) forward: open a revision of the plan and "
                "move the planned start. {reason}"
            ),
            person=person_label(actor),
            start=localized_date(action.planned_start),
            reason=reason,
        )
    notify(
        cycle.owner,
        key=_earlier_start_key(action, project),
        title=format_lazy(
            gettext_lazy("Earlier start requested: {action} for {project}"),
            action=action.code,
            project=project.code,
        ),
        message=message,
        link=action.plan_url,
        actor=actor,
        about=action,
    )


def plan_allowed_start(project):
    """The start its plan's current action windows allow a planned project (today once one is open),
    when its planned start is later; else None. The project page offers to adjust it (R9-PLAN-04)."""
    from django.utils import timezone

    from work.models import ProjectStatus

    if project.status != ProjectStatus.PLANNED or not project.planned_start:
        return None
    today = timezone.localdate()
    starts = [
        start
        for start, end in current_action_links(project.planning_action_links).values_list(
            "action__planned_start", "action__planned_end"
        )
        if start and (end is None or end >= today)
    ]
    allowed = max(min(starts), today) if starts else None
    return allowed if allowed and allowed < project.planned_start else None


def current_action_links(links):
    """Of the project links, those to actions of each plan's current revision; draft and superseded
    copies do not commit the project."""
    return links.filter(action__plan_revision=F("action__plan_revision__plan__current_revision"))


def aligned_objective_ids(project):
    actions = current_action_links(project.planning_action_links).values("action")
    return set(
        ICTObjectiveAlignment.objects.filter(
            Q(ict_objective_version__direct_actions__in=actions)
            | Q(ict_objective_version__tactical_objectives__actions__in=actions)
            | Q(ict_objective_version__tactical_objectives__operational_objectives__actions__in=actions)
            | Q(ict_objective_version__goals__actions__in=actions)
        ).values_list("institutional_objective_version__objective_id", flat=True)
    )


def portfolio_plan_for_user(actor, pk):
    try:
        plan = get_object_or_404(
            ICTPlan.objects.select_related("cycle", "current_revision"),
            pk=pk,
            kind__in=["TACTICAL", "CONSOLIDATED"],
            cycle__in=scoped_planning_cycles(actor),
        )
    except ValidationError as exc:
        raise Http404(gettext("Nonexistent plan.")) from exc
    ensure_cycle_manager(actor, plan.cycle)
    return plan


def portfolio_unit_id(plan):
    if plan.unit_id:
        return plan.unit_id
    if plan.cycle.scope == PlanningScope.INSTITUTIONAL:
        return None
    units = list(plan.cycle.covered_units.values_list("pk", flat=True)[:2])
    return units[0] if len(units) == 1 else None


@transaction.atomic
def link_plan_portfolio(*, actor, plan, portfolio):
    from work.ppm_services import require_manage, save_audited

    # Lock the plan first so concurrent requests cannot create two associations.
    plan = ICTPlan.objects.select_for_update().get(pk=plan.pk)
    portfolio_plan_for_user(actor, plan.pk)
    portfolio = ManagementPortfolio.objects.select_for_update().get(pk=portfolio.pk)
    require_manage(actor, portfolio)
    if portfolio.planning_plan_id == plan.pk:
        return portfolio
    if portfolio.planning_plan_id or ManagementPortfolio.objects.filter(planning_plan=plan).exists():
        raise ValidationError(
            gettext(
                "The IT tactical plan or portfolio already has an association. Open the associated portfolio."
            )
        )
    if portfolio.unit_id != portfolio_unit_id(plan):
        raise ValidationError(
            gettext(
                "The portfolio coverage must match the IT tactical plan: use a portfolio of the plan unit (or of the cycle unit) or an organizational portfolio for cycles with multiple units."
            )
        )
    portfolio.planning_plan = plan
    save_audited(actor, portfolio)
    from core.review import record_transition

    record_transition(plan, actor, "PLANNING_PORTFOLIO_LINK", metadata={"portfolio_id": str(portfolio.pk)})
    return portfolio
