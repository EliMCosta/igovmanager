"""Read-only, actor-scoped guidance for the risk execution gate."""

from urllib.parse import urlencode, urlsplit
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.holders import holds
from core.issues import Issue
from core.localization import localized_date
from core.permissions import scope_queryset
from governance import models as m
from governance.services import pdca, planning_access, planning_workspace

# ponytail: first entries per kind; the planning list holds the rest.
PATH_LIMIT = 5


def action_origin(user, action, reference):
    """Resolve the risk that opened this action, through the reader's risk scope."""
    from governance.services.institutional_risks import visible_risks

    try:
        risk_id = UUID(reference)
    except ValueError:
        return None
    risk = visible_risks(user).filter(pk=risk_id).first()
    return risk if risk and pdca.risk_actions(risk).filter(pk=action.pk).exists() else None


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
            else gettext("via monitoring update %(period)s — provisional until that period is approved")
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

    paths, allowed, authorized, latest = [], {}, {}, {}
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
        updates = {update.risk_id: update for update in period.risk_updates.select_related("linked_risk")}
        for planned in (
            planning_workspace.monitoring_targets(period, "risk", user)
            .filter(action__isnull=False)
            .select_related("action__plan_revision__plan", "action__solution")
        ):
            update = updates.get(planned.pk)
            replaced = update.linked_risk if update and update.linked_risk_id not in {None, risk.pk} else None
            if replaced and replaced.status != m.RiskStatus.CLOSED:
                continue  # The update already reports another corporate risk that is still open.
            # One permission check per cycle, owner and action, not per plan risk.
            key = (cycle.pk, planned.owner_id, "update" if update else "create")
            if key not in allowed:
                allowed[key] = can_update_monitoring_item(user, cycle, owner_id=key[1], action=key[2])
            if not allowed[key]:
                continue
            # The update covers the risk only through an action authorized today.
            if planned.action_id not in authorized:
                authorized[planned.action_id] = pdca.action_authorized(planned.action)
            if not authorized[planned.action_id]:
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
            names = {
                "period": _period_label(period),
                "code": planned.code,
                "plan": period.plan_revision.plan.code,
            }
            if not replaced:
                text = (
                    gettext(
                        "Record this risk in the %(period)s monitoring update of plan risk %(code)s (%(plan)s)."
                    )
                    % names
                )
            # The risk form only lists risks in the user's scope, so only those are named.
            elif scope_queryset(m.GovernanceRisk.objects.filter(pk=replaced.pk), user).exists():
                text = gettext(
                    "Re-point the %(period)s monitoring update of plan risk %(code)s (%(plan)s) "
                    "from the closed risk %(closed)s to this risk."
                ) % {**names, "closed": replaced.code}
            else:
                text = (
                    gettext(
                        "Re-point the %(period)s monitoring update of plan risk %(code)s (%(plan)s) "
                        "from a closed risk to this risk."
                    )
                    % names
                )
            paths.append(Issue(text, url=url + "?" + urlencode(query)))
            if len(paths) > PATH_LIMIT:
                return paths  # Enough to show the limit and the "more" link.
    return paths


def planning_managers(user, unit_id):
    """Same contacts as the project planning gate: who holds planning management in the unit."""
    from core.models import CapabilityCode
    from work.permissions import eligible_users

    return eligible_users(
        {str(unit_id)} if unit_id else set(), capability=CapabilityCode.PLANNING_MANAGE, action="update"
    ).exclude(pk=user.pk)


def _coverage_subject(actor, risk, baseline, indicator=None, project=None, continuity_plan=None):
    """The record's unit, and whether ``actor`` may ask for coverage of it."""
    if indicator:
        from core.models import CapabilityCode
        from core.permissions import has_action_capability

        return indicator.unit_id, has_action_capability(
            actor, CapabilityCode.INDICATORS_MANAGE, "update", unit_id=str(indicator.unit_id or "")
        )
    if project:
        from work.permissions import can_manage_project

        return project.unit_id, can_manage_project(actor, project)
    if continuity_plan:
        from core.models import CapabilityCode
        from core.permissions import has_action_capability

        return continuity_plan.unit_id, (
            actor.pk == continuity_plan.owner_id
            or has_action_capability(
                actor, CapabilityCode.CONTINUITY_MANAGE, "update", unit_id=str(continuity_plan.unit_id or "")
            )
        )
    if risk:
        from governance.services.risks import can_manage_risk

        return risk.unit_id, holds(actor, risk, "owner") or can_manage_risk(actor, risk)
    from compliance.permissions import can_manage_program

    return baseline.program.unit_id, can_manage_program(actor, baseline.program, action="update")


def can_request_coverage(actor, paths, *, risk=None, baseline=None):
    """Only where the "Ask a planning manager" entry is shown (no path offers a link) and someone can be asked."""
    if not any(path.asks for path in paths) or any(path.url for path in paths):
        return False
    unit_id, allowed = _coverage_subject(actor, risk, baseline)
    return allowed and planning_managers(actor, unit_id).exists()


def baseline_planning(user, baseline):
    """(readiness, references, planning item, paths) of a baseline's planning panel.

    Paths (and so the "Ask" entry) are built only when no commitment covers it or its planning
    readiness item is not ready.
    """
    from compliance.models import BaselineState
    from compliance.services.programs import baseline_readiness

    readiness = baseline_readiness(baseline) if baseline.state == BaselineState.DRAFT else []
    references = pdca.baseline_references(baseline, user)
    planning_item = next((item for item in readiness if item["key"] == "planning"), None)
    paths = []
    if not references or (planning_item and not planning_item["ready"]):
        paths = planning_paths(user, baseline=baseline)
    return readiness, references, planning_item, paths


def _request_offered(actor, risk, baseline):
    """The page's own rule: the "Ask" entry is shown for this record."""
    if risk:
        return bool(coverage(risk, actor)["request_url"])
    return can_request_coverage(actor, baseline_planning(actor, baseline)[3], baseline=baseline)


def _subject_code(risk, baseline, indicator=None, project=None, continuity_plan=None):
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    if indicator or project or continuity_plan:
        return (indicator or project or continuity_plan).code
    if risk:
        return risk.code
    return format_lazy(
        gettext_lazy("{value0} · revision {value1} · SCF {value2}"),
        value0=baseline.program.code,
        value1=baseline.revision,
        value2=baseline.release.version,
    )


def subject_link(risk=None, baseline=None, indicator=None, project=None, continuity_plan=None):
    if indicator:
        return reverse("management:indicator-detail", args=[indicator.pk])
    if project:
        return reverse("management:project-detail", args=[project.pk])
    if continuity_plan:
        return reverse("management:continuity-detail", args=[continuity_plan.pk])
    if risk:
        return reverse("management:risk-detail", args=[risk.pk]) + "#risk-planning"
    return reverse("compliance:baseline-detail", args=[baseline.pk])


def _names(users):
    from core.forms import person_label

    names = [person_label(user) for user in users]
    return ", ".join(names[:3]) + ("…" if len(names) > 3 else "")


def _open_requests(risk, baseline, indicator=None, project=None, continuity_plan=None):
    return m.PlanningCoverageRequest.objects.filter(
        risk=risk,
        baseline=baseline,
        indicator=indicator,
        project=project,
        continuity_plan=continuity_plan,
        fulfilled_at__isnull=True,
    )


def request_planning_coverage(
    actor, *, risk=None, baseline=None, indicator=None, project=None, continuity_plan=None, reason=""
):
    from django.db import transaction

    from work.project_services import lock_graph

    with transaction.atomic():
        lock_graph()
        return _request_planning_coverage(
            actor,
            risk=risk,
            baseline=baseline,
            indicator=indicator,
            project=project,
            continuity_plan=continuity_plan,
            reason=reason,
        )


def _request_planning_coverage(
    actor, *, risk=None, baseline=None, indicator=None, project=None, continuity_plan=None, reason=""
):
    """The record's owner or manager asks the unit's planning managers to provide planning coverage.

    The request stays open until the plan covers the record; asking again while it is open notifies
    no one. Returns (request, planning managers, created).
    """
    from django.core.exceptions import PermissionDenied
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    from core.forms import person_label
    from core.review import notify

    unit_id, allowed = _coverage_subject(actor, risk, baseline, indicator, project, continuity_plan)
    if not allowed:
        raise PermissionDenied
    mine = (
        _open_requests(risk, baseline, indicator, project, continuity_plan)
        .filter(requested_by=actor)
        .exists()
    )
    if indicator or project or continuity_plan:
        subject = indicator or project or continuity_plan
        offered = (
            subject.active
            if indicator
            else subject.status in {"PLANNED", "COMPLETED"}
            if project
            else subject.status != m.ContinuityPlanStatus.RETIRED
        )
        try:
            if indicator:
                pdca.require_indicator(indicator)
            elif project:
                pdca.require_project(project)
            else:
                pdca.require_continuity(continuity_plan)
        except ValidationError:
            pass
        else:
            offered = False
    else:
        offered = _request_offered(actor, risk, baseline)
    if not mine and not offered:
        raise ValidationError(gettext("This record needs no planning coverage request."))
    managers = list(planning_managers(actor, unit_id))
    if not managers:
        raise ValidationError(gettext("No planning manager of this unit can be asked."))
    item, created = m.PlanningCoverageRequest.objects.get_or_create(
        risk=risk,
        baseline=baseline,
        indicator=indicator,
        project=project,
        continuity_plan=continuity_plan,
        requested_by=actor,
        fulfilled_at=None,
        defaults={"reason": reason.strip()},
    )
    if created:
        code = _subject_code(risk, baseline, indicator, project, continuity_plan)
        subject_pk = (risk or baseline or indicator or project or continuity_plan).pk
        for manager in managers:
            notify(
                manager,
                key=f"planning-coverage-request:{subject_pk}:{manager.pk}:{item.pk}",
                title=format_lazy(gettext_lazy("Planning coverage requested: {value0}"), value0=code),
                message=format_lazy(
                    gettext_lazy("{value0} asks for planning coverage of {value1}."),
                    value0=person_label(actor),
                    value1=code,
                ),
                link=subject_link(risk, baseline, indicator, project, continuity_plan),
                actor=actor,
                about=item,
            )
    return item, managers, created


def coverage_requests(actor, *, risk=None, baseline=None, indicator=None, project=None, continuity_plan=None):
    """The record's open coverage requests as panel lines, and whether ``actor`` made one of them."""
    from core.forms import person_label

    unit_id = (
        baseline.program.unit_id if baseline else (risk or indicator or project or continuity_plan).unit_id
    )
    lines, mine = [], False
    for item in (
        _open_requests(risk, baseline, indicator, project, continuity_plan)
        .select_related("requested_by")
        .order_by("created_at")
    ):
        mine = mine or item.requested_by_id == actor.pk
        lines.append(
            gettext("Coverage requested on %(date)s by %(person)s from %(names)s.")
            % {
                "date": localized_date(timezone.localtime(item.created_at).date()),
                "person": person_label(item.requested_by),
                "names": _names(planning_managers(item.requested_by, unit_id)),
            }
        )
    return lines, mine


def coverage_requests_to_answer(user):
    """Open coverage requests of records in units where ``user`` manages planning (``planning_managers``)."""
    from core.models import CapabilityCode
    from core.permissions import CapabilityGrants

    grants = CapabilityGrants(user)
    open_requests = (
        m.PlanningCoverageRequest.objects.filter(fulfilled_at__isnull=True)
        .filter(
            (
                Q(risk__isnull=False)
                & grants.scope_q(CapabilityCode.PLANNING_MANAGE, "update", "risk__unit_id")
            )
            | (
                Q(baseline__isnull=False)
                & grants.scope_q(CapabilityCode.PLANNING_MANAGE, "update", "baseline__program__unit_id")
            )
            | (
                Q(indicator__isnull=False)
                & grants.scope_q(CapabilityCode.PLANNING_MANAGE, "update", "indicator__unit_id")
            )
            | (
                Q(project__isnull=False)
                & grants.scope_q(CapabilityCode.PLANNING_MANAGE, "update", "project__unit_id")
            )
            | (
                Q(continuity_plan__isnull=False)
                & grants.scope_q(CapabilityCode.PLANNING_MANAGE, "update", "continuity_plan__unit_id")
            )
        )
        .exclude(requested_by=user)
        .exclude(_needs_no_coverage())
    )
    # Covered since it was asked (settling runs at the next approval or daily job): nothing to answer.
    # ponytail: checks each open request of the user's units per call; settle on write if they pile up.
    covered = [
        item.pk
        for item in open_requests.select_related(
            "risk", "baseline__program", "baseline__release", "indicator", "project", "continuity_plan"
        )
        if _covered(item)
    ]
    return open_requests.exclude(pk__in=covered)


def _covered(item) -> bool:
    """Whether the plan now covers the record a coverage request asked about."""
    try:
        if item.indicator_id:
            pdca.require_indicator(item.indicator)
        elif item.project_id:
            pdca.require_project(item.project)
        elif item.continuity_plan_id:
            pdca.require_continuity(item.continuity_plan)
        else:
            pdca.require_risk(item.risk) if item.risk_id else pdca.require_baseline(item.baseline)
    except ValidationError:
        return False
    return True


def _needs_no_coverage():
    """As on the panels: a closed or accepted risk, a replaced baseline or an archived program's."""
    return (
        Q(risk__status=m.RiskStatus.CLOSED)
        | Q(risk__response=m.RiskResponse.ACCEPT)
        | Q(baseline__state="SUPERSEDED")
        | Q(baseline__program__status="ARCHIVED")
        | Q(indicator__active=False)
        | Q(project__status="CANCELLED")
        | Q(continuity_plan__status=m.ContinuityPlanStatus.RETIRED)
    )


def settle_coverage_requests():
    """Fulfil the open coverage requests whose record is now covered and tell each requester; close
    silently those whose record needs no coverage any more, so they do not block a new request.

    Runs inside the approvals that can cover a record and in the daily planning job (coverage that
    starts later or comes from a monitoring update), each taking ``lock_graph()`` first.
    """
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    from core.review import notify, settle_notifications

    pending = m.PlanningCoverageRequest.objects.filter(fulfilled_at__isnull=True)
    needless = set(pending.filter(_needs_no_coverage()).values_list("pk", flat=True))
    # ponytail: checks every open request on each run; scope them by cycle if they pile up.
    for item in pending.select_for_update(of=("self",)).select_related(
        "risk",
        "baseline__program",
        "baseline__release",
        "indicator",
        "project",
        "continuity_plan",
        "requested_by",
    ):
        if item.pk not in needless and not _covered(item):
            continue
        item.fulfilled_at = timezone.now()
        item.save(update_fields=["fulfilled_at", "updated_at"])
        # The planners' notices of this request, answered or not needed any more.
        settle_notifications(f"planning-coverage-request:{item.subject.pk}:")
        if item.pk in needless:
            continue
        code = _subject_code(item.risk, item.baseline, item.indicator, item.project, item.continuity_plan)
        notify(
            item.requested_by,
            key=f"planning-coverage-granted:{item.pk}",
            title=format_lazy(gettext_lazy("Planning coverage granted: {value0}"), value0=code),
            message=format_lazy(gettext_lazy("The plan now covers {value0}."), value0=code),
            link=item.subject_url,
        )


def settle_after_update(update):
    """A monitoring update that links a risk may cover it: answer the requests it fulfils now."""
    from django.db import transaction

    from work.project_services import lock_graph

    if not update.linked_risk_id:
        return
    with transaction.atomic():
        # The graph lock first, as in every command that settles requests.
        lock_graph()
        settle_coverage_requests()


def _urgent_start_pending(risk, baseline):
    """Whether an urgent start for the actions covering the record awaits deliberation."""
    actions = (
        pdca.risk_actions(risk)
        if risk
        else m.PlanningAction.objects.filter(management_commitments__baseline=baseline).exclude(
            plan_revision__state="DISCARDED"
        )
    )
    pending = m.PlanningExecutionAuthorization.objects.filter(
        action__in=actions, decision="PENDING", regularize_by__gte=timezone.localdate()
    ).select_related("action")
    return any(
        pdca.same_action_definition(item.snapshot, pdca.action_definition(item.action)) for item in pending
    )


def planning_paths(user, *, risk=None, baseline=None):
    """Where ``user`` can obtain planning coverage for a risk or a baseline, or whom to ask.

    Entries with a url are paths the user may follow, offered only when they can authorize
    coverage today (``pdca.action_authorized``'s conditions); an editable revision that cannot
    says why and links to the fix. With no such path, cycle managers are offered a revision of
    the approved plan in effect, and, with no link at all, an entry names who can act, unless
    the user manages a covering cycle being worked on (a draft, a revision in deliberation or a
    plan in effect): that planner covers it. Only cycles covering the subject's unit count, and
    only actions the user may see.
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
    # A revision already committed to the baseline or covering the risk is explained by its own row.
    revisions = revisions.exclude(
        pk__in=baseline.planning_commitments.values("plan_revision_id")
        if baseline
        else pdca.risk_actions(risk).values("plan_revision_id")
    )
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
    more = len(paths) > PATH_LIMIT
    paths = paths[:PATH_LIMIT]
    runnable = bool(paths)
    today = timezone.localdate()
    restricted, offered, notes = {}, 0, 0
    for revision in editable:
        cycle = revision.plan.cycle
        if cycle.pk not in restricted:
            restricted[cycle.pk] = planning_access.can_view_cycle(user, cycle, restricted=True)
        actions = revision.planningactions.select_related("plan_revision__plan", "solution").order_by("code")
        if not restricted[cycle.pk]:
            # As in the planning workspace, restricted actions and annexes stay hidden.
            actions = actions.exclude(visibility=m.PlanningVisibility.RESTRICTED).exclude(
                annex__visibility=m.PlanningVisibility.RESTRICTED
            )
        actions = list(actions)
        # Only a revision with an action able to run today can be authorized for today.
        runs = any(pdca.action_executable(action, today) for action in actions)
        adds = bool(risk) and revision.start_date <= today <= revision.end_date
        if runs or adds:
            offered += 1
            if offered > PATH_LIMIT:
                more = True  # Only paths that can authorize today count towards the limit.
                break
            runnable = True
        elif not actions or notes >= PATH_LIMIT:
            continue
        names = {"plan": revision.plan.code, "revision": revision.revision}
        if adds:
            paths.append(
                Issue(
                    gettext("Add an action for this risk to %(plan)s, revision %(revision)s.") % names,
                    url=_create_url("action", revision, "governance_risks", risk.pk),
                )
            )
        if runs and risk:
            paths.append(
                Issue(
                    gettext(
                        "Tie this risk to an existing action of %(plan)s, revision %(revision)s, through a plan risk."
                    )
                    % names,
                    url=_create_url("risk", revision, "linked_risk", risk.pk),
                )
            )
        elif runs:
            paths.append(
                Issue(
                    gettext(
                        "Add a management commitment for this baseline to %(plan)s, revision %(revision)s."
                    )
                    % names,
                    url=_create_url("commitment", revision, "baseline", baseline.pk),
                )
            )
        elif actions:
            # The manager edits this draft, so the note links to where its cause is fixed.
            notes += 1
            if revision.start_date > today:
                # No window edit can cover today: the action cannot start before its plan.
                paths.append(
                    Issue(
                        gettext(
                            "Revision %(revision)s of %(plan)s starts on %(date)s and cannot authorize coverage before then."
                        )
                        % {**names, "date": localized_date(revision.start_date)}
                    )
                )
                continue
            reason = pdca.authorization_reason(actions[0])
            paths.append(
                Issue(
                    gettext(
                        "No action of %(plan)s, revision %(revision)s, can authorize coverage today. %(reason)s"
                    )
                    % {**names, "reason": reason},
                    url=reason.url,
                )
            )
    if more:
        paths.append(Issue(gettext("See more options in planning."), url=reverse("management:planning-list")))
    if not runnable:
        # Nothing can authorize today: an approved plan in effect can still be revised to cover it.
        for plan in (
            m.ICTPlan.objects.filter(
                cycle__in=scoped,
                current_revision__state="APPROVED",
                current_revision__start_date__lte=today,
                current_revision__end_date__gte=today,
            )
            .exclude(kind=m.ICTPlanKind.STRATEGIC)
            .exclude(revisions__state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"])
            .select_related("cycle")
            .order_by("code")[:PATH_LIMIT]
        ):
            if plan.cycle_id not in manages:
                manages[plan.cycle_id] = planning_workspace.managers(user, plan.cycle, action="create")
            if manages[plan.cycle_id]:
                paths.append(
                    Issue(
                        gettext(
                            "No other plan revision can authorize it today: create a revision of the approved "
                            "plan %(plan)s and cover it with an action whose window includes today."
                        )
                        % {"plan": plan.code},
                        url=reverse("management:planning-plan-revision-create", args=[plan.pk]),
                    )
                )
    if (
        not any(path.url for path in paths)
        and not _urgent_start_pending(risk, baseline)
        # Whoever edits a covering cycle being worked on does it, instead of asking another planner.
        and not any(
            planning_workspace.managers(user, cycle)
            for cycle in scoped.filter(
                Q(owner=user) | Q(team_memberships__user=user, team_memberships__active=True)
            )
            .filter(
                Q(plans__revisions__state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"])
                | Q(plans__current_revision__state="APPROVED", plans__current_revision__end_date__gte=today)
            )
            .prefetch_related(None)
            .distinct()
        )
    ):
        names = ", ".join(person_label(manager) for manager in planning_managers(user, unit_id)[:PATH_LIMIT])
        ask = Issue(
            gettext("Ask a planning manager to do it: %(names)s.") % {"names": names}
            if names
            else gettext("Ask the unit's planning management to do it.")
        )
        ask.asks = True
        paths.append(ask)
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


def reachable_url(actor, url):
    """``url``, or the revision's PDCA page when it opens an action edit page ``actor`` cannot use."""
    from django.urls import resolve

    if not url:
        return url
    match = resolve(urlsplit(url).path)
    if match.url_name != "planning-content-edit":
        return url
    revision = m.ICTPlanRevision.objects.select_related("plan__cycle").get(pk=match.kwargs["parent_pk"])
    editable = planning_workspace.managers(actor, revision.plan.cycle)
    try:
        planning_access.editable(revision)
    except ValidationError:
        editable = False
    return url if editable else reverse("management:planning-pdca", args=[revision.pk])


def _pending(action, reason):
    """The action's checklist, ending with the authorization cause when the checklist does not state it
    (a window, a draft to submit, a deliberation or an urgent start awaited)."""
    pending = pdca.action_pending(action)
    if reason and not any(item in reason for item in pending):
        pending.append(reason)
    today = timezone.localdate()
    if action.plan_revision.plan.kind == m.ICTPlanKind.STRATEGIC:
        detail = gettext("Detail the strategic macro action in a tactical plan before linking execution.")
        if not any(detail in str(item) for item in pending):
            pending.append(Issue(detail))
    if not action.planned_start <= today <= action.planned_end:
        pending.append(
            Issue(
                gettext("Execution window: %(start)s to %(end)s; today is outside this window.")
                % {
                    "start": localized_date(action.planned_start),
                    "end": localized_date(action.planned_end),
                }
            )
        )
    if action.plan_revision.state != m.ICTPlanRevisionState.APPROVED:
        pending.append(Issue(gettext("The plan revision still needs its required deliberations.")))
    return pending


def coverage(risk, actor):
    from core.forms import person_label

    if not pdca.planning_enforced():
        return None
    actions = list(pdca.risk_actions(risk).select_related("plan_revision__plan__cycle", "owner"))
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
        url += "&" + urlencode({"focus_action": action.pk, "source_risk": risk.pk})
        reason = pdca.authorization_reason(action)
        editable = planning_workspace.managers(actor, cycle)
        try:
            planning_access.editable(revision)
        except ValidationError:
            editable = False
        edit_path = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
        edit_url = f"{edit_path}?{urlencode({'source_risk': risk.pk})}" if editable else None
        resolution_url = reason.url if reason and editable else url
        if resolution_url == edit_path:
            resolution_url = edit_url
        rows.append(
            {
                "title": str(action),
                "reason": reason,
                "url": url + "#item-" + str(action.pk),
                "edit_url": edit_url,
                # Reading the workspace is safe even when the actor cannot edit the action.
                "resolution_url": resolution_url,
                # Whoever edits the revision sees all that is left at once, not one cause at a time.
                "pending": _pending(action, reason) if editable else [],
                "planned_start": action.planned_start,
                "planned_end": action.planned_end,
                "provenance": provenance[action.pk],
                "owner": person_label(action.owner),
                "revision_state": revision.get_state_display(),
                "revision_url": planning_workspace.cycle_url(
                    cycle, "plan", revision=revision, section="approvals"
                ),
            }
        )
    from governance.services.planning_value import can_refer

    new = risk is None or risk._state.adding
    # An accepted risk is not treated, so the gate does not apply (as in risk_next_action).
    accepted = not new and risk.response == m.RiskResponse.ACCEPT
    # A closed risk keeps its links as history, with nothing left to do.
    closed = not new and risk.status == m.RiskStatus.CLOSED
    # Only a risk still waiting for coverage has planning to regularize.
    regularizing = state != "AUTHORIZED" and not (new or accepted or closed)
    paths = planning_paths(actor, risk=risk) if regularizing else []
    requests, mine = coverage_requests(actor, risk=risk) if regularizing else ([], False)
    # The planners the oldest open request waits for: they hold the next step on the risk.
    planners = (
        list(planning_managers(_open_requests(risk, None).earliest("created_at").requested_by, risk.unit_id))
        if requests
        else []
    )
    return {
        "state": state,
        "coverage_state": state,
        "has_link": bool(actions),
        "revision_approved": any(action.plan_revision.state == "APPROVED" for action in actions),
        "regularizing": regularizing,
        "label": labels[state],
        "request_url": reverse("management:risk-planning-request", args=[risk.pk])
        if not mine and can_request_coverage(actor, paths, risk=risk)
        else "",
        "requests": requests,
        "planners": planners,
        "new": new,
        "accepted": accepted,
        "closed": closed,
        "risk": risk,
        "rows": rows,
        "paths": paths,
        "can_refer": bool(not new and can_refer(actor, risk, "source_risk")),
    }


def flash_coverage_request(request, *, risk=None, baseline=None):
    """Ask for coverage on behalf of the signed-in user and flash who was notified, or why not."""
    from django.contrib import messages

    from core.forms import person_label

    try:
        item, managers, created = request_planning_coverage(request.user, risk=risk, baseline=baseline)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request,
            gettext("Coverage requested from: {value0}.").format(
                value0=", ".join(person_label(user) for user in managers)
            )
            if created
            else gettext("You already requested coverage on %(date)s from %(names)s.")
            % {"date": localized_date(timezone.localtime(item.created_at).date()), "names": _names(managers)},
        )


def coverage_request_panel(actor, *, indicator=None, project=None, continuity_plan=None, blocked=False):
    """Contextual hand-off and its history, on an already authorized record detail."""
    subject = indicator or project or continuity_plan
    unit_id, allowed = _coverage_subject(actor, None, None, indicator, project, continuity_plan)
    rows = list(
        subject.planning_coverage_requests.select_related("requested_by").order_by("-created_at")[:20]
    )
    mine = any(row.requested_by_id == actor.pk and row.fulfilled_at is None for row in rows)
    route_name = (
        "management:indicator-planning-request"
        if indicator
        else "management:project-planning-request"
        if project
        else "management:continuity-planning-request"
    )
    return {
        "rows": rows,
        "url": reverse(route_name, args=[subject.pk])
        if blocked and allowed and not mine and planning_managers(actor, unit_id).exists()
        else "",
    }
