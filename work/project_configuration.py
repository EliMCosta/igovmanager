"""Project portfolio references and derived consultation responsibilities."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

from core.permissions import authorized_queryset


def approach_defaults(approach):
    agile = approach == "SCRUM"
    return {
        "gantt_enabled": not agile,
        "kanban_enabled": agile,
        "default_scheduling_mode": "MANUAL" if agile else "AUTO",
    }


def require_project_view(project, view):
    if view in {"gantt", "kanban"} and not getattr(project, f"{view}_enabled"):
        raise Http404(gettext("This view is disabled in project settings."))


def validate_traditional_tasks(project):
    """Preflight an approach change without rewriting existing task records."""
    incompatible = project.tasks.filter(
        (Q(parent__isnull=True) & ~Q(structure_type="PACKAGE"))
        | Q(assignee__isnull=True, required_role__isnull=True, required_capability__isnull=True)
    )
    if incompatible.exists():
        raise ValidationError(
            {
                "approach": gettext(
                    "Before switching to Traditional, place every task and milestone in a delivery "
                    "and give every item an owner or assignment-pool requirement."
                )
            }
        )


def project_product_managers(project, actor=None):
    products, services = project.products.all(), project.services.all()
    if actor is not None:
        products, services = authorized_queryset(products, actor), authorized_queryset(services, actor)
    return (
        get_user_model()
        .objects.filter(
            Q(pk__in=products.values("owner_id")) | Q(pk__in=services.values("owner_id")),
            is_active=True,
        )
        .distinct()
        .order_by("first_name", "last_name", "username")
    )


def is_portfolio_participant(user, project):
    # .all() reuses a list's prefetch; a project links few portfolio items.
    return user.is_active and any(
        item.owner_id == user.pk for item in (*project.products.all(), *project.services.all())
    )


def project_team(project, actor):
    owners = {owner.pk: owner for owner in project_product_managers(project, actor)}
    rows = []
    for member in project.memberships.select_related("user", "unit"):
        rows.append(
            {
                "user": member.user,
                "unit": member.unit,
                "membership": member,
                "portfolio_owner": member.user_id in owners,
            }
        )
        owners.pop(member.user_id, None)
    rows.extend(
        {"user": owner, "unit": None, "membership": None, "portfolio_owner": True}
        for owner in owners.values()
    )
    return rows


def portfolio_rows(project, actor):
    rows = []
    from .catalog_links import module_enabled

    for name, route in (("products", "product-detail"), ("services", "service-detail")):
        if not module_enabled(name):
            continue
        rows.extend(
            {
                "item": item,
                "route": f"management:{route}",
                "kind": name,
            }
            for item in authorized_queryset(getattr(project, name).all(), actor).select_related("owner")
        )
    from .catalog_links import visible_releases, visible_versions
    from .release_models import ProjectReleaseLink

    versions = {v.pk: v for v in visible_versions(actor).filter(project_links__project=project)}
    releases = visible_releases(actor)
    by_version = {}
    for link in ProjectReleaseLink.objects.filter(
        contribution__project=project,
        item__release__in=releases,
        contribution__version_id__in=versions,
    ).select_related("item__release"):
        by_version.setdefault(link.contribution.version_id, []).append(link.item.release)
    for row in rows:
        field = "product_id" if row["kind"] == "products" else "service_id"
        row["versions"] = [
            {"item": version, "releases": by_version.get(version.pk, [])}
            for version in versions.values()
            if getattr(version, field) == row["item"].pk
        ]
    return rows


def portfolio_issues(project, actor):
    from work.catalog_links import module_enabled

    names = [name for name in ("products", "services") if module_enabled(name)]
    if not names:
        return []
    if not any(getattr(project, name).exists() for name in names):
        from core.issues import Issue
        from work.permissions import can_manage_project

        # Leads to the settings' product section, for whoever may change it (R10-PLAN-03).
        return [
            Issue(
                gettext("Select at least one product or service before starting or resuming the project."),
                url=reverse("management:project-edit", args=[project.pk]) + "#id_version_links_group"
                if actor and can_manage_project(actor, project)
                else None,
            )
        ]
    issues = []
    for name in names:
        invalid = getattr(project, name).filter(Q(owner__isnull=True) | Q(owner__is_active=False))
        visible = authorized_queryset(invalid, actor)
        issues.extend(
            gettext("%(item)s needs an active owner in the portfolio.") % {"item": item.name}
            for item in visible
        )
        if invalid.exclude(pk__in=visible.values("pk")).exists():
            issues.append(
                gettext("A restricted portfolio item needs an active owner. Contact its administrator.")
            )
    return issues


def planning_issues(project, actor=None):
    """Why starting (or reopening) the project would fail the planning gate, if it would.

    Preserve per-action links and direct unlinked projects to planning, where a
    planning manager can associate the project with an action's execution. For an
    ``actor`` who cannot fix them there, the links give way to the managers' names.
    """
    if project.status not in {"PLANNED", "COMPLETED"} or not project.pk:
        return []

    from core.issues import Issue
    from governance.services import pdca

    try:
        pdca.require_project(project)
    except ValidationError as exc:
        planning_url = reverse("management:planning-list")
        # Only an unlinked project gets the "link it" hint; linked ones fail on scope or authorization.
        hint = (
            []
            if project.planning_action_links.exists()
            else [gettext("A planning manager can link this project in the plan action's execution links.")]
        )
        issues = [
            error.message
            if isinstance(error.message, Issue)
            else Issue(" ".join([str(error.message), *hint]), url=planning_url)
            for error in exc.error_list
        ]
        if actor is not None:
            # The linked actions' cycles fix a linked project; an unlinked one, those covering its unit.
            cycles = {
                link.action.plan_revision.plan.cycle
                for link in project.planning_action_links.select_related("action__plan_revision__plan__cycle")
            }
            contacts = planning_contacts(actor, {project.unit_id}, cycles or None)
            if contacts is not None:
                # The fix needs planning management: name who has it instead of linking to a 403.
                ask = gettext("Ask: %(names)s.") % {"names": ", ".join(contacts)} if contacts else ""
                issues = [Issue(" ".join(filter(None, [str(issue), ask]))) for issue in issues]
        return issues
    return []


PLANNING_GATE_TITLES = {
    "governance.performanceindicator": gettext_lazy(
        "No IT plan coverage for this indicator: its measurements cannot be sent for review until then."
    ),
    "governance.continuityplan": gettext_lazy(
        "No IT plan coverage for this continuity plan: its exercises cannot be completed until then."
    ),
    "governance.changeassessment": gettext_lazy(
        "No IT plan coverage for this change: it cannot be completed until then."
    ),
    "governance.release": gettext_lazy(
        "No IT plan coverage for this release: its stages cannot run until then."
    ),
}
# The gate runs when a change is completed, not started: say so where the task wording says "starting".
PLANNING_GATE_LINK_WORDING = {
    "governance.changeassessment": gettext_lazy(
        "Link this change's activity or its routine to an authorized plan action before completing it."
    ),
}


def planning_gate(record, actor):
    """What the planning gate would refuse at the record's final step, shown before anyone types.

    Runs the gate that step runs (``require_indicator``, ``require_continuity``, or
    ``require_task_start`` on the record's execution tasks) without raising, so the warning and
    the refusal cannot drift apart. None when it passes; else the record's ``title``, the
    gate's ``issues`` linked to planning, ``contacts`` as in ``planning_contacts`` and, for whom
    may link an unlinked execution task, ``link_actions`` (``plan_action_links``).
    """
    from core.issues import Issue
    from governance.services import pdca

    label = record._meta.label_lower
    url = reverse("management:planning-list")
    unlinked = None
    try:
        if label == "governance.performanceindicator":
            pdca.require_indicator(record)
        elif label == "governance.continuityplan":
            pdca.require_continuity(record)
        else:
            from governance.services.execution_authority import source_policy, source_tasks

            from .execution import require_task_start, task_actions

            for task in source_tasks(record):
                if source_policy(task) != "EXECUTION":
                    continue
                try:
                    require_task_start(task)
                except ValidationError:
                    # A linked action is fixed on its execution page; an unlinked task is linked
                    # from the gate's list of plan actions.
                    if action := task_actions(task).first():
                        url = reverse("management:planning-action-projects", args=[action.pk])
                    else:
                        url, unlinked = None, task
                    raise
    except ValidationError as exc:
        starting = gettext("Link this activity or its routine to an authorized plan action before starting.")
        contacts = planning_contacts(actor, {record.unit_id})
        return {
            "title": PLANNING_GATE_TITLES[label],
            "issues": [
                error.message
                if isinstance(error.message, Issue)
                else Issue(
                    PLANNING_GATE_LINK_WORDING.get(label, error.message)
                    if error.message == starting
                    else error.message,
                    url=url,
                )
                for error in exc.error_list
            ],
            "contacts": contacts,
            "link_actions": plan_action_links(actor, {record.unit_id}, unlinked)
            if unlinked and contacts is None
            else None,
        }
    return None


def plan_action_links(actor, unit_ids, task=None):
    """The plan actions the actor may link the units' work to, each with its execution page
    (``task`` preselected): a cycle manager clears the planning gate from there (XCUT-03).

    Only actions that authorize the work once linked (``pdca.action_authorized``, the check a
    start runs), executed by one of the units or by no unit in particular. The query narrows to
    the cycles and today's window; the shared predicate decides.
    """
    from urllib.parse import urlencode

    from django.utils import timezone

    from governance.models import ICTPlanKind, PlanningAction
    from governance.services.pdca import action_authorized
    from governance.services.planning_access import covering_cycles
    from governance.services.planning_workspace import managers

    units = {str(unit) for unit in unit_ids if unit}
    cycles = [cycle for cycle in covering_cycles(units) if managers(actor, cycle)]
    today = timezone.localdate()
    actions = (
        PlanningAction.objects.filter(
            plan_revision__plan__cycle__in=cycles,
            # The execution-links page edits only these states (work.planning.planning_action).
            plan_revision__state__in=("DRAFT", "RETURNED", "APPROVED"),
            planned_start__lte=today,
            planned_end__gte=today,
        )
        # Drafts authorize only through an approved urgent start: skip the costly check otherwise.
        .filter(Q(plan_revision__state="APPROVED") | Q(execution_authorizations__decision="APPROVED"))
        .distinct()
        .filter(Q(execution_unit__isnull=True) | Q(execution_unit__in=units))
        .exclude(plan_revision__plan__kind=ICTPlanKind.STRATEGIC)
        .select_related("plan_revision__plan", "solution")
        .order_by("code")
    )
    query = f"?{urlencode({'task': task.pk})}" if task else ""
    return [
        {"action": action, "url": reverse("management:planning-action-projects", args=[action.pk]) + query}
        for action in actions
        if action_authorized(action)
    ]


def planning_contacts(actor, unit_ids, cycles=None):
    """None when the actor may link plan actions in the units, else who may (an empty list: nobody).

    Linking takes a cycle manager (owner or team, with planning management): those of ``cycles``,
    by default the active cycles covering the units. With no such cycle, the units' planning
    managers, who may start one.
    """
    from core.forms import person_label
    from core.models import CapabilityCode
    from core.permissions import has_action_capability
    from governance.services.planning_access import covering_cycles, cycle_managers
    from work.permissions import eligible_users

    units = {str(unit) for unit in unit_ids if unit}
    cycles = list(covering_cycles(units) if cycles is None else cycles)
    if cycles:
        managers = cycle_managers(cycles)
        if actor in managers:
            return None
    elif all(
        has_action_capability(actor, CapabilityCode.PLANNING_MANAGE, "update", unit_id=unit)
        for unit in units or {""}
    ):
        return None
    else:
        managers = eligible_users(units, capability=CapabilityCode.PLANNING_MANAGE, action="update")
    # ponytail: the first five managers; a long list helps nobody pick whom to ask.
    return [person_label(user) for user in managers[:5]]


def require_portfolio_ready(project, actor):
    issues = portfolio_issues(project, actor)
    if issues:
        raise ValidationError(issues)
