"""Read models for the planning workspace; writes remain in domain services."""

from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import Truncator
from django.utils.translation import gettext, gettext_lazy, pgettext

from core.issues import Issue
from core.list_filters import query_params
from core.localization import display_value
from core.models import CapabilityCode
from core.permissions import scope_queryset
from governance import models as m
from governance.forms import FIELD_LABELS
from governance.models import (
    ICTPlanKind,
    InstitutionalObjectiveVersion,
    PlanningFoundationState,
    PlanningNeedState,
)
from governance.services import planning as domain
from governance.services import planning_access
from governance.services.planning_spreadsheets import can_export_planning

TABS = (
    ("overview", gettext_lazy("Overview")),
    ("preparation", gettext_lazy("Preparation")),
    ("needs", gettext_lazy("Needs")),
    ("plan", gettext_lazy("Plan")),
    ("execution", gettext_lazy("Monitoring")),
    ("versions", gettext_lazy("History and publication")),
)
SECTIONS = (
    ("strategy", gettext_lazy("Strategy")),
    ("solutions", gettext_lazy("Solutions and goals")),
    ("actions", gettext_lazy("Actions and delivery")),
    ("resources", gettext_lazy("Resources and risks")),
    ("approvals", gettext_lazy("Review and submit")),
)


def suggest_content_defaults(form, parent, actor):
    """Prepare reviewable defaults only for a new, unsubmitted planning record."""
    if form.is_bound or not form.instance._state.adding:
        return
    cycle = parent.cycle if isinstance(parent, m.PlanningFoundationRevision) else parent.plan.cycle

    def suggest(name, value, explanation):
        if name not in form.fields or value is None or form.initial.get(name) not in (None, ""):
            return
        form.initial[name] = value
        field = form.fields[name]
        # format_html keeps a help that links somewhere (R5-PLAN-04) a link.
        field.help_text = format_html(
            gettext("{value0} {value1} Review before saving."), value0=field.help_text, value1=explanation
        )

    context = objective = None
    for name in (
        "document_revision",
        "objective",
        "strategic_objective",
        "tactical_objective",
        "operational_objective",
        "goal",
        "action",
    ):
        field = form.fields.get(name)
        if field is None:
            continue
        choices = field.queryset
        if hasattr(choices.model, "visibility") and not planning_access.can_view_cycle(
            actor, cycle, restricted=True
        ):
            choices = choices.exclude(visibility=m.PlanningVisibility.RESTRICTED)
        selected = form.initial.get(name)
        if selected:
            # URL context must pass the same scope validation as a submitted choice.
            try:
                candidate = field.clean(selected)
            except ValidationError:
                form.initial.pop(name, None)
                continue
            if not choices.filter(pk=candidate.pk).exists():
                form.initial.pop(name, None)
                continue
        elif field.required:
            candidates = list(choices[:2])
            candidate = candidates[0] if len(candidates) == 1 else None
            if candidate:
                suggest(name, candidate.pk, gettext("Only option available in this context."))
        else:
            candidate = None
        if name in ("strategic_objective", "goal", "action"):
            context = candidate
        elif name in ("objective", "tactical_objective", "operational_objective") and candidate:
            objective = candidate

    macro = None
    if "strategic_action" in form.fields and form.initial.get("strategic_action"):
        macro = form.fields["strategic_action"].queryset.filter(pk=form.initial["strategic_action"]).first()
    if isinstance(form.instance, m.PlanningGoal) and context is not None:
        deadline = min(context.target_date, parent.end_date)
        if deadline >= parent.start_date:
            suggest(
                "target_date",
                deadline,
                gettext("The proposed deadline from the objective and duration of the plan."),
            )
    elif macro is not None:
        # Inside the window of the strategic action that authorizes it (R10-PLAN-01).
        window = gettext("Within the window of strategic action %(code)s.") % {"code": macro.code}
        start = max(parent.start_date, macro.planned_start)
        suggest("planned_start", start, window)
        target = getattr(context, "target_date", None)
        end = min(target, macro.planned_end) if target and target >= start else macro.planned_end
        suggest("planned_end", end, window)  # a goal due before the window opens does not bound it
    elif isinstance(form.instance, m.PlanningAction) and context is not None:
        suggest("planned_start", parent.start_date, gettext("Suggested start from the duration of the plan."))
        suggest("planned_end", context.target_date, gettext("Suggested deadline from the finish line."))
    elif isinstance(form.instance, m.PlanningMilestone) and context is not None:
        suggest("due_date", context.planned_end, gettext("Suggested deadline from the action."))
    owner_source = context or objective
    if owner_source is not None and "owner" in form.fields and owner_source.owner.is_active:
        suggest("owner", owner_source.owner_id, gettext("Responsible suggested from the selected link."))


GROUPS = {
    "preparation": (
        ("reference", m.PlanningReferenceDocument, gettext_lazy("References")),
        ("principle", m.PlanningPrinciple, gettext_lazy("Principles and guidelines")),
        ("stakeholder", m.PlanningStakeholder, gettext_lazy("Stakeholders")),
        ("foundation-section", m.PlanningFoundationSection, gettext_lazy("Complementary sections")),
    ),
    "needs": (
        ("maturity", m.PlanningMaturityAssessment, gettext_lazy("Governance maturity")),
        ("capability", m.PlanningCapabilityAssessment, gettext_lazy("Technology capability inventory")),
        ("swot", m.PlanningSWOTItem, gettext_lazy("SWOT analysis")),
        ("foundation-section", m.PlanningFoundationSection, gettext_lazy("Diagnostic sections")),
    ),
    "strategy": (
        ("strategic-reference", m.PlanningStrategicReference, gettext_lazy("Strategic instrument alignment")),
        ("theme", m.PlanningStrategicTheme, gettext_lazy("Themes")),
        ("plan-section", m.PlanningPlanSection, gettext_lazy("Complementary texts")),
    ),
    "actions": (
        ("annex", m.PlanningAnnex, gettext_lazy("Thematic annexes")),
        (
            "improvement-proposal",
            m.PlanningImprovementProposal,
            gettext_lazy("Proposals for improvement received"),
        ),
        ("commitment", m.PlanningManagementCommitment, gettext_lazy("Control commitments and continuity")),
        ("tactical-objective", m.PlanningTacticalObjective, gettext_lazy("Tactical objectives")),
        ("operational-objective", m.PlanningOperationalObjective, gettext_lazy("Operational objectives")),
        ("goal", m.PlanningGoal, gettext_lazy("Goals")),
        ("action", m.PlanningAction, gettext_lazy("Actions")),
        ("milestone", m.PlanningMilestone, gettext_lazy("Milestones")),
    ),
    "resources": (
        ("resource-envelope", m.PlanningResourceEnvelope, gettext_lazy("Budget and capacity limits")),
        ("personnel", m.PlanningPersonnelAction, gettext_lazy("Staff")),
        ("budget", m.PlanningBudgetItem, gettext_lazy("Budget")),
        ("risk", m.PlanningRisk, gettext_lazy("Risks")),
        ("critical-factor", m.PlanningCriticalSuccessFactor, gettext_lazy("Critical success factors")),
    ),
}


def cycle_url(
    cycle,
    tab="overview",
    *,
    revision=None,
    section=None,
    foundation=None,
    plan=None,
    filters=None,
):
    params = {
        key: value
        for key, value in query_params(filters).lists()
        if key in {"q", "cycle", "year", "state", "focus"} and value
    }
    params["tab"] = tab
    if revision:
        params["revision"] = str(getattr(revision, "pk", revision))
        if plan is None:
            selected = (
                revision
                if isinstance(revision, m.ICTPlanRevision)
                else m.ICTPlanRevision.objects.select_related("plan").filter(pk=revision).first()
            )
            plan = selected.plan if selected else None
    if foundation:
        params["foundation"] = str(getattr(foundation, "pk", foundation))
    if section:
        params["section"] = section
    if plan:
        route = (
            "management:planning-tactical-detail"
            if plan.kind == ICTPlanKind.TACTICAL
            else "management:planning-strategy-detail"
        )
        target = reverse(route, args=[plan.pk])
    else:
        target = reverse("management:planning-cycle-detail", args=[getattr(cycle, "pk", cycle)])
    return target + "?" + urlencode(params, doseq=True)


def planning_form_return_url(request, *, cycle=None, template=None):
    """Validate form context before writes and return to the plan or the planning list."""
    identifiers = {}
    for key in ("plan", "revision"):
        if request.GET.get(key):
            try:
                identifiers[key] = UUID(request.GET[key])
            except ValueError:
                raise Http404 from None
    # A new cycle cannot own a plan or revision from an existing cycle.
    if identifiers and cycle is None and template is None:
        raise Http404
    plan = revision = None
    if identifiers:
        cycles = planning_access.scoped_planning_cycles(request.user)
        if cycle is not None:
            cycles = cycles.filter(pk=cycle.pk)
        if template is not None:
            cycles = cycles.filter(template=template)
        plans = m.ICTPlan.objects.filter(cycle__in=cycles).select_related("cycle")
        if "plan" in identifiers:
            plan = get_object_or_404(plans, pk=identifiers["plan"])
        if "revision" in identifiers:
            revisions = m.ICTPlanRevision.objects.filter(plan__in=plans).select_related("plan__cycle")
            if plan is not None:
                revisions = revisions.filter(plan=plan)
            revision = get_object_or_404(revisions, pk=identifiers["revision"])
            plan = revision.plan
    request.planning_form_plan = plan
    if plan is not None:
        return cycle_url(plan.cycle, plan=plan, revision=revision, filters=request.GET)
    target = reverse("management:planning-list")
    query = urlencode(
        [
            (k, v)
            for k in request.GET
            if k in {"q", "cycle", "year", "state", "focus"}
            for v in request.GET.getlist(k)
            if v
        ]
    )
    return target + ("?" + query if query else "")


def visible(queryset, user, cycle):
    return planning_access._visible(
        queryset, public=False, restricted=planning_access.can_view_cycle(user, cycle, restricted=True)
    )


def inherited_links(revision, user):
    """Running work the revision's actions inherited from the previous revision, listed at submission.

    Information, not a pending item: the links keep the work running; each action's execution page
    confirms or removes them.
    """
    from work.models import PlanningActionProjectLink, PlanningActionRoutineLink, PlanningActionTaskLink
    from work.permissions import project_queryset_for_user, task_queryset_for_user
    from work.routines import visible_routines

    actions = visible(m.PlanningAction.objects.filter(plan_revision=revision), user, revision.plan.cycle)
    rows = []
    for model, field, targets in (
        (PlanningActionProjectLink, "project", project_queryset_for_user(user)),
        (PlanningActionTaskLink, "task", task_queryset_for_user(user)),
        (PlanningActionRoutineLink, "routine", visible_routines(user)),
    ):
        links = model.objects.filter(
            action__in=actions,
            **{
                f"{field}__in": targets,
                # Inherited: the same work also executes the action this one revises.
                f"{field}__planning_action_links__action": F("action__predecessor_action"),
            },
        )
        rows += [
            {
                "action": link.action.code,
                "label": str(getattr(link, field)),
                "url": reverse("management:planning-action-projects", args=[link.action_id]),
            }
            for link in links.select_related("action", field)
        ]
    return sorted(rows, key=lambda row: (row["action"], row["label"]))


def inventory_summary(foundation, user):
    """The needs inventory as its decider weighs it: triage outcomes, then accepted needs by position."""
    campaign = getattr(foundation, "need_campaign", None)
    if campaign is None:
        return [], []
    needs = list(
        visible(campaign.needs.exclude(state=PlanningNeedState.DRAFT), user, foundation.cycle)
        .select_related("unit")
        .prefetch_related("scores__criterion")
    )
    # A bare state ("Accepted 2") does not say what is counted: name the needs (PLAN2-04).
    labels = {
        PlanningNeedState.SUBMITTED: gettext("Needs submitted"),
        PlanningNeedState.RETURNED: gettext("Needs returned"),
        PlanningNeedState.ACCEPTED: gettext("Needs accepted"),
        PlanningNeedState.MERGED: gettext("Needs merged"),
        PlanningNeedState.REJECTED: gettext("Needs rejected"),
    }
    counts = {}
    for need in needs:
        label = labels.get(need.state, need.get_state_display())
        counts[label] = counts.get(label, 0) + 1
    accepted = domain.ranked_needs(need for need in needs if need.state == PlanningNeedState.ACCEPTED)
    return (
        [(label, count) for label, count in counts.items()],
        [
            gettext("%(need)s · %(unit)s · score %(score)s · position %(position)s")
            % {"need": need, "unit": need.unit.code, "score": need.weighted_score, "position": position}
            for position, need in enumerate(accepted, start=1)
        ],
    )


def revision_differences(revision, user):
    """What the revision adds, removes or changes in actions, solutions, goals, budget and capacity against the
    one it revises."""
    previous, cycle = revision.predecessor, revision.plan.cycle
    rows = []

    def value(item, name):
        # A related record by what it shows: a strategic action retargeted to its new copy is unchanged.
        raw = getattr(item, name)
        return str(raw) if raw is not None and item._meta.get_field(name).is_relation else raw

    def shown(item, name):
        field = item._meta.get_field(name)
        raw = getattr(item, name)
        return Truncator(str(display_value(field, raw))).chars(80) if raw not in (None, "") else "—"

    def compare(model, kind, link, fields, own=lambda item: item.pk, related=(), links=()):
        """``link`` maps an item to the key its origin has under ``own``; a changed item lists what changed
        (R11-PLAN-03), and ``links`` names the records it gained or lost from the many-to-many sets listed."""
        from governance.services.planning_solutions import related as readable_records

        items = model.objects.select_related(*related).prefetch_related(*links)
        current = list(visible(items.filter(plan_revision=revision), user, cycle))
        earlier = list(visible(items.filter(plan_revision=previous), user, cycle)) if previous else []
        before = {own(item): item for item in earlier}
        # Only records the reader may read are named.
        readable = {
            name: set(
                readable_records(user, model._meta.get_field(name).related_model)
                .filter(pk__in={row.pk for item in (*current, *earlier) for row in getattr(item, name).all()})
                .values_list("pk", flat=True)
            )
            for name in links
        }

        def linked(item, name):
            return {row.pk: str(row) for row in getattr(item, name).all() if row.pk in readable[name]}

        kept = set()
        for item in current:
            origin = before.get(link(item))
            if origin is None:
                rows.append((pgettext("plan difference", "Added"), kind, str(item), []))
                continue
            kept.add(link(item))
            details = [
                f"{FIELD_LABELS.get(name, str(model._meta.get_field(name).verbose_name).capitalize())}: "
                f"{shown(origin, name)} → {shown(item, name)}"
                for name in fields
                if value(item, name) != value(origin, name)
            ]
            for name in links:
                now, was = linked(item, name), linked(origin, name)
                parts = [
                    text % {"names": ", ".join(sorted(names[pk] for pk in names.keys() - other.keys()))}
                    for text, names, other in (
                        (gettext("added %(names)s"), now, was),
                        (gettext("removed %(names)s"), was, now),
                    )
                    if names.keys() - other.keys()
                ]
                if parts:
                    label = str(model._meta.get_field(name).verbose_name).capitalize()
                    details.append(f"{FIELD_LABELS.get(name, label)}: {'; '.join(parts)}")
            if details:
                rows.append((pgettext("plan difference", "Changed"), kind, str(item), details))
        rows.extend(
            (pgettext("plan difference", "Removed"), kind, str(item), [])
            for key, item in before.items()
            if key not in kept
        )

    compare(
        m.PlanningAction,
        gettext("Action"),
        lambda item: item.predecessor_action_id,
        (
            "title",
            "planned_start",
            "planned_end",
            "owner",
            "execution_unit",
            "strategic_action",
            "estimated_person_days",
        ),
        related=("owner", "execution_unit", "strategic_action"),
        links=(
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
            "governance_risks",
            "linked_indicators",
        ),
    )
    compare(
        m.PlanningSolution,
        gettext("Solution"),
        lambda item: item.predecessor_id,
        ("title", "description", "analysis_level"),
    )

    # Goals and budget items carry no lineage: a code, and an action's year and category, are the same
    # item across revisions (R10-PLAN-03).
    def code(item):
        return item.code

    compare(m.PlanningGoal, gettext("Goal"), code, ("title", "target_description", "target_date"), own=code)

    def budget_key(item):
        return (item.action.code if item.action_id else None), item.fiscal_year, item.category

    compare(
        m.PlanningBudgetItem,
        gettext("Budget item"),
        budget_key,
        ("planned_amount", "expense_nature", "funding_source", "appropriation"),
        own=budget_key,
        related=("action", "appropriation"),
    )

    def envelope_key(item):
        # Envelopes carry no lineage: a unit and fiscal year are the same capacity across revisions.
        return item.unit_id, item.fiscal_year

    compare(
        m.PlanningResourceEnvelope,
        gettext("Capacity"),
        envelope_key,
        ("available_budget", "available_person_days", "operating_person_days"),
        own=envelope_key,
    )
    compare(
        m.PlanningIndicatorCommitment,
        gettext("Planning indicator commitment"),
        lambda item: item.indicator_id,
        (
            "baseline_value",
            "target_value",
            "target_date",
            "ambition",
            "objective",
            "tactical_objective",
            "operational_objective",
        ),
        own=lambda item: item.indicator_id,
        related=("indicator", "objective", "tactical_objective", "operational_objective"),
    )
    compare(
        m.PlanningManagementCommitment,
        gettext("Planning management commitment"),
        lambda item: (item.action.code, item.baseline_id, item.continuity_plan_id),
        ("scope", "expected_result", "verification_method", "resources"),
        own=lambda item: (item.action.code, item.baseline_id, item.continuity_plan_id),
        related=("action", "baseline", "continuity_plan"),
    )
    from work.models import PlanningActionProjectLink
    from work.permissions import project_queryset_for_user

    actions = visible(
        m.PlanningAction.objects.filter(plan_revision__in=[revision, previous] if previous else [revision]),
        user,
        cycle,
    )
    execution_links = PlanningActionProjectLink.objects.filter(
        action__in=actions,
        project__in=project_queryset_for_user(user),
    ).select_related("action", "project")
    now, was = {}, {}
    for item in execution_links:
        target = now if item.action.plan_revision_id == revision.pk else was
        target[(item.action.code, item.project_id)] = f"{item.action.code} · {item.project}"
    for label, current, other in (
        (pgettext("plan difference", "Added"), now, was),
        (pgettext("plan difference", "Removed"), was, now),
    ):
        rows.extend(
            (label, gettext("Project"), text, []) for key, text in current.items() if key not in other
        )
    return rows


def derivable_solutions(user, revision):
    """Solutions its strategic revision chose that a tactical draft has not detailed yet (R3-PLAN-04)."""
    from governance.services.planning_solutions import visible as visible_solutions

    if revision.plan.kind != ICTPlanKind.TACTICAL or not revision.strategic_plan_revision_id:
        return []
    return list(
        visible_solutions(user)
        .filter(plan_revision=revision.strategic_plan_revision_id, state="SELECTED")
        .exclude(code__in=m.PlanningSolution.objects.filter(plan_revision=revision).values("code"))
        .order_by("code")
    )


def unsolved_need_notices(revision, user, cycle):
    """Accepted needs of the revision's inventory that no solution of this strategic revision answers,
    each with a "New solution" link carrying it (R8-PLAN-02). A notice, not a submission issue: a
    strategic plan may leave a need to a later revision. IT staff needs are met by personnel actions."""
    needs = visible(
        m.PlanningNeed.objects.filter(campaign__foundation=revision.foundation_id, state="ACCEPTED")
        .exclude(category="PERSONNEL")
        .exclude(solutions__plan_revision=revision)
        .order_by("code"),
        user,
        cycle,
    )
    create = reverse("management:planning-value-create", args=["solutions"])
    # A consolidated plan covers strategy and tactics: the missing solution is not called strategic
    # (R17 review).
    message = (
        gettext("Need %(code)s, accepted in the inventory, has no strategic solution yet: create one.")
        if revision.plan.kind == ICTPlanKind.STRATEGIC
        else gettext(
            "Need %(code)s, accepted in the inventory, has no solution in this plan yet: create one."
        )
    )
    return [
        Issue(
            message % {"code": need.code},
            url=f"{create}?{urlencode({'revision': revision.pk, 'need': need.pk})}",
        )
        for need in needs
    ]


def tactical_supersession_notices(revision, user, cycle):
    """The in-force tactical plans that approving the strategic ``revision`` takes out of force (those it does
    not hold, ``tactical_holds``) until a new tactical revision is approved, each without a draft with
    the way to open one for whoever may (R9-PLAN-02). A notice, not a submission issue: the approval stays
    allowed."""
    if (
        revision.plan.kind != ICTPlanKind.STRATEGIC
        or not revision.predecessor_id
        or revision.state not in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}
    ):
        return []
    plans = (
        m.ICTPlan.objects.filter(
            cycle=cycle,
            kind=ICTPlanKind.TACTICAL,
            current_revision__strategic_plan_revision__plan=revision.plan,
        )
        .select_related("current_revision")
        .order_by("code")
    )
    # The others stay in force until their successor is approved.
    if plans:
        match = domain.strategy_match(revision)
        plans = [plan for plan in plans if not domain.tactical_holds(plan.current_revision, revision, match)]
    can_open = managers(user, cycle, action="create")
    notices = []
    for plan in plans:
        values = {"plan": plan.code, "revision": plan.current_revision.revision}
        # A draft follows the new strategy, but the plan stays out of force until that draft is approved.
        if plan.revisions.filter(state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"]).exists():
            notices.append(
                Issue(
                    gettext(
                        "Approving this revision takes %(plan)s revision %(revision)s out of force until its "
                        "draft, which follows the new strategy, is approved."
                    )
                    % values
                )
            )
            continue
        notices.append(
            Issue(
                gettext(
                    "Approving this revision takes %(plan)s revision %(revision)s out of force until a new "
                    "tactical revision is approved: open its draft first so it follows the new strategy."
                )
                % values,
                url=reverse("management:planning-plan-revision-create", args=[plan.pk]) if can_open else None,
            )
        )
    return notices


def managers(user, cycle, action="update"):
    try:
        planning_access.ensure_cycle_manager(user, cycle, action=action)
        return True
    except PermissionDenied:
        return False


def recorders(user, cycle, body):
    from core.people import people
    from work.permissions import eligible_users

    result = []
    if cycle.external_decisions:
        # External acts are recorded by IT planning managers, not by the body members.
        candidates = eligible_users(
            planning_access.cycle_unit_ids(cycle), capability=CapabilityCode.PLANNING_MANAGE
        )
    else:
        candidates = people(
            get_user_model()
            .objects.filter(is_active=True)
            .filter(Q(pk__in=body.members.values("pk")) | Q(pk=body.chair_id))
        )
    for candidate in candidates:
        try:
            domain._validate_decision_recorder(candidate, user, cycle, body)
        except ValidationError:
            continue
        result.append(candidate)
    return result


def editable_foundation(foundation, phase):
    if not foundation:
        return False
    states = (
        {"PREPARATION_DRAFT", "PREPARATION_RETURNED"}
        if phase == "preparation"
        else {"DIAGNOSIS_DRAFT", "INVENTORY_RETURNED"}
    )
    return foundation.state in states


def related_items(item, field, user, cycle):
    queryset = getattr(item, field).all()
    names = {f.name for f in queryset.model._meta.fields}
    if "visibility" in names:
        queryset = visible(queryset, user, cycle)
    # Needs belong to the cycle: its visibility rule governs them, as in the needs tab.
    if "unit" in names and queryset.model is not m.PlanningNeed:
        queryset = scope_queryset(queryset, user)
    return queryset


def relation_links(item, user, cycle, *, m2m_cache: dict[str, list] | None = None):
    links = []
    names = {f.name for f in item._meta.many_to_many}
    for field, route in (
        ("services", "service-detail"),
        ("products", "product-detail"),
        ("applications", "application-detail"),
        ("configuration_items", "configuration-item-detail"),
        ("processes", "process-detail"),
        ("contracts", "contract-detail"),
        ("governance_risks", "risk-detail"),
        ("linked_indicators", "indicator-detail"),
    ):
        if field in names:
            targets = (
                m2m_cache[field]
                if m2m_cache is not None and field in m2m_cache
                else related_items(item, field, user, cycle)
            )
            links.extend(
                (str(target), reverse("management:" + route, args=[target.pk])) for target in targets
            )
    if "needs" in names:
        needs = (
            m2m_cache["needs"]
            if m2m_cache is not None and "needs" in m2m_cache
            else related_items(item, "needs", user, cycle).select_related("campaign")
        )
        links.extend(
            (
                str(need),
                cycle_url(cycle, "needs", foundation=need.campaign.foundation_id) + f"#need-{need.pk}",
            )
            for need in needs
        )
    return links


def health_indicators(objective, user, cycle):
    """KPIs of the assets an objective touches: guardrails its key results must not degrade."""
    scope = Q()
    for field, fk in (
        ("services", "service"),
        ("products", "product"),
        ("applications", "application"),
        ("configuration_items", "configuration_item"),
        ("processes", "process"),
    ):
        ids = [item.pk for item in related_items(objective, field, user, cycle)]
        if ids:
            scope |= Q(**{f"{fk}__in": ids})
    if not scope:
        return []
    measurements = planning_access.visible_indicator_measurements(
        m.IndicatorMeasurement.objects.filter(state=m.MeasurementState.APPROVED), user
    ).order_by("-period_end", "-approved_at", "-pk")
    return [
        {"indicator": indicator, "measurement": measurements.filter(indicator=indicator).first()}
        for indicator in scope_queryset(
            m.PerformanceIndicator.objects.filter(scope, active=True), user
        ).order_by("code")
    ]


def _average_progress(commitments):
    values = [commitment.ui_key_result["progress"] for commitment in commitments]
    if all(value is None for value in values):
        return None
    return round(sum(value or 0 for value in values) / len(values))


def objective_tree(objective, revision, indicators, user, cycle):
    """Attach the plan hierarchy under an IT strategic objective.

    Strategic level (strategic/consolidated plans): key results, strategic goals and macro actions.
    Tactical level (tactical/consolidated plans): tactical objectives → KPIs/KRIs, goals, programs →
    operational objectives → KPIs, goals, actions and their projects. ``indicators`` are the revision's
    visible commitments, already carrying ``ui_key_result``.
    """
    from work.planning import project_references
    from work.ppm_services import visible as ppm_visible

    def actions(queryset):
        rows = list(visible(queryset.prefetch_related("needs"), user, cycle))
        for action in rows:
            action.ui_needs = related_items(action, "needs", user, cycle)
            action.ui_projects = project_references(action, user)
        return rows

    # Tactical plans list every action aligned to the strategic objective directly.
    direct = {} if revision.plan.kind == ICTPlanKind.TACTICAL else {"goal__isnull": True}
    objective.ui_actions = actions(
        m.PlanningAction.objects.filter(plan_revision=revision, objective=objective, **direct)
    )
    objective.ui_key_results = [item for item in indicators if item.objective_id == objective.pk]
    objective.ui_goals = list(
        visible(
            m.PlanningGoal.objects.filter(plan_revision=revision, strategic_objective=objective), user, cycle
        )
    )
    for goal in objective.ui_goals:
        goal.ui_actions = actions(goal.actions.filter(plan_revision=revision))
    objective.ui_tactical_objectives = list(
        visible(
            m.PlanningTacticalObjective.objects.filter(plan_revision=revision, strategic_objective=objective),
            user,
            cycle,
        )
    )
    programs = ppm_visible(user, "program")
    for tactical in objective.ui_tactical_objectives:
        tactical.ui_actions = actions(tactical.actions.all())
        tactical.ui_indicators = [item for item in indicators if item.tactical_objective_id == tactical.pk]
        tactical.ui_progress = _average_progress(tactical.ui_indicators)
        tactical.ui_goals = list(visible(tactical.goals.all(), user, cycle))
        tactical.ui_programs = list(programs.filter(tactical_objectives=tactical))
        tactical.ui_operational_objectives = list(
            visible(tactical.operational_objectives.select_related("program"), user, cycle)
        )
        for operational in tactical.ui_operational_objectives:
            operational.ui_indicators = [
                item for item in indicators if item.operational_objective_id == operational.pk
            ]
            operational.ui_progress = _average_progress(operational.ui_indicators)
            operational.ui_program = next(
                (program for program in tactical.ui_programs if program.pk == operational.program_id), None
            )
            operational.ui_goals = list(visible(operational.goals.all(), user, cycle))
            operational.ui_actions = actions(operational.actions.all())


def _budget_ledger(item, user, values, links):
    """What the ledger charged to a budget item and its earlier revisions, and where to see the entries."""
    from core.localization import format_money
    from core.navigation import can_read_navigation
    from governance.services.contracts import item_totals

    totals = item_totals(item, user=user)
    values = [
        *values,
        (gettext("Committed"), format_money(totals["committed"])),
        (gettext("Recognized"), format_money(totals["settled"])),
        (gettext("Paid"), format_money(totals["paid"])),
    ]
    if can_read_navigation(user, "finance"):
        url = reverse("management:finance-entry-list") + "?" + urlencode({"item": item.pk})
        links = [*links, (gettext("Financial entries"), url)]
    return values, links


def _appropriation_link(item, user, links):
    """Lead a funded budget item to its appropriation for budget readers who may open it."""
    from core.navigation import can_read_navigation
    from governance.services.finance import appropriations_for

    if (
        item.appropriation_id
        and can_read_navigation(user, "finance")
        and appropriations_for(user).filter(pk=item.appropriation_id).exists()
    ):
        url = reverse("management:finance-appropriation-detail", args=[item.appropriation_id])
        links = [*links, (gettext("Appropriation"), url)]
    return links


def content_groups(key, parent, user, cycle, editable):
    result = []
    if not parent:
        return result
    for kind, model, title in GROUPS.get(key, ()):
        if isinstance(parent, m.ICTPlanRevision):
            if (
                parent.plan.kind == ICTPlanKind.STRATEGIC
                and key in {"actions", "resources"}
                and kind not in {"goal", "action", "budget", "resource-envelope"}
            ):
                continue
            if parent.plan.kind == ICTPlanKind.TACTICAL and kind == "theme":
                continue
        field = "foundation" if key in {"preparation", "needs"} else "plan_revision"
        rows = []
        fk_names = [
            f.name
            for f in model._meta.fields
            if f.is_relation and f.many_to_one and f.name not in {"foundation", "plan_revision"}
        ]
        items = model.objects.filter(**{field: parent})
        if fk_names:
            items = items.select_related(*fk_names)
        if kind == "commitment" and not planning_access.can_view_cycle(user, cycle, restricted=True):
            items = items.exclude(action__visibility="RESTRICTED").exclude(
                action__annex__visibility="RESTRICTED"
            )
        if kind == "foundation-section":
            items = (
                items.filter(template_section__phase="DIAGNOSIS")
                if key == "needs"
                else items.exclude(template_section__phase="DIAGNOSIS")
            )
        visible_items = list(visible(items, user, cycle))
        for item in visible_items:
            values = []
            excluded = {
                "id",
                "created_at",
                "updated_at",
                "sort_order",
                "visibility",
                "foundation",
                "plan_revision",
                "predecessor_action",
                "code",
                "title",
            }
            for f in item._meta.fields:
                if f.name in excluded:
                    continue
                value = getattr(
                    item, "get_" + f.name + "_display", lambda field=f, obj=item: getattr(obj, field.name)
                )()
                if f.is_relation and value is not None:
                    allowed = f.related_model.objects.filter(pk=value.pk)
                    related_fields = {field.name for field in f.related_model._meta.fields}
                    if "visibility" in related_fields:
                        allowed = visible(allowed, user, cycle)
                    if "unit" in related_fields:
                        allowed = scope_queryset(allowed, user)
                    if not allowed.exists():
                        continue
                if value is not None and value != "":
                    label = FIELD_LABELS.get(f.name, str(f.verbose_name).capitalize())
                    values.append((label, str(display_value(f, value))))
            m2m_cache: dict[str, list] = {}
            for f in item._meta.many_to_many:
                qs = related_items(item, f.name, user, cycle)
                if f.name == "needs":
                    qs = qs.select_related("campaign")
                rel_list = list(qs)
                m2m_cache[f.name] = rel_list
                values.append(
                    (
                        FIELD_LABELS.get(f.name, str(f.verbose_name).capitalize()),
                        ", ".join(str(x) for x in rel_list) or "—",
                    )
                )
            links = relation_links(item, user, cycle, m2m_cache=m2m_cache)
            if kind == "budget" and item.action_id:
                values, links = _budget_ledger(item, user, values, links)
            if kind == "budget":
                links = _appropriation_link(item, user, links)
            rows.append(
                {
                    "item": item,
                    "title": getattr(item, "title", None)
                    or getattr(item, "name", None)
                    or getattr(item, "category", None)
                    or getattr(item, "code", None)
                    or str(item),
                    "values": values,
                    "links": links,
                    "linked_risk_visible": bool(
                        kind == "risk"
                        and item.linked_risk_id
                        and scope_queryset(
                            m.GovernanceRisk.objects.filter(pk=item.linked_risk_id), user
                        ).exists()
                    ),
                }
            )
        result.append(
            {
                "kind": kind,
                "title": title,
                "rows": rows,
                "parent": parent,
                "editable": editable,
                "creatable": kind != "improvement-proposal",
                "deletable": kind != "improvement-proposal",
                "query": "?phase=diagnosis" if kind == "foundation-section" and key == "needs" else "",
            }
        )
    return result


def _destination_needs_attention(row):
    """Keep the destination editor visible for the issues checked by _need_disposition_issues."""
    decision = row["decision"]
    if decision and decision.state == "DEFERRED":
        return row["covered"] or not decision.reason.strip()
    # Included needs still require coverage; coverage also resolves an absent/pending decision.
    return not row["covered"]


def _spend_level(request):
    level = request.GET.get("spend_level", "1")
    return int(level) if level.isascii() and level.isdigit() and 1 <= int(level) <= 10 else 1


def workspace(request, cycle):
    from governance.services import planning_tactical

    user = request.user
    from governance.services.action_alignment import coverage_warnings
    from governance.services.planning_value import plan_solution_choices, resource_position

    can_manage = managers(user, cycle)
    plans = list(cycle.plans.select_related("current_revision", "unit"))
    from work.ppm_services import visible as visible_management_records

    portfolios = {
        obj.planning_plan_id: obj
        for obj in visible_management_records(user, "portfolio").filter(planning_plan__cycle=cycle)
    }
    revisions = list(
        m.ICTPlanRevision.objects.filter(plan__cycle=cycle)
        .select_related("plan", "foundation", "strategic_plan_revision")
        .order_by("-revision", "plan__kind")
    )
    for plan in plans:
        plan.visible_portfolio = portfolios.get(plan.pk)
        plan.has_open_revision = any(
            r.plan_id == plan.pk and r.state in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}
            for r in revisions
        )
        # Taken out of force by a strategy approval: a draft that follows the new strategy brings it back
        # (R9-PLAN-05).
        plan.out_of_force = (
            plan.kind == ICTPlanKind.TACTICAL
            and not plan.current_revision_id
            and any(r.plan_id == plan.pk and r.state == "SUPERSEDED" for r in revisions)
        )
    drafts = [r for r in revisions if r.state in {"DRAFT", "RETURNED"}]
    selected_id = request.GET.get("revision")
    revision = next((r for r in revisions if str(r.pk) == selected_id), None)
    if selected_id and revision is None:
        raise Http404(gettext("Nonexistent revision in this cycle."))
    focused_plan = getattr(request, "planning_plan", None)
    if revision and focused_plan and revision.plan_id != focused_plan.pk:
        raise Http404(gettext("The revision does not belong to this plan."))
    if focused_plan is None and request.GET.get("plan"):
        plan_param = request.GET.get("plan")
        focused_plan = next((p for p in plans if str(p.pk) == plan_param), None)
        if focused_plan is None:
            raise Http404(gettext("Nonexistent plan in this cycle."))
        if revision and revision.plan_id != focused_plan.pk:
            raise Http404(gettext("The revision does not belong to this plan."))
    if focused_plan is None:
        focused_plan = (
            revision.plan
            if revision
            else next((p for p in plans if p.kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}), None)
        )
    related_plans = [p for p in plans if not focused_plan or p.pk != focused_plan.pk]
    for related in related_plans:
        related.workspace_url = cycle_url(cycle, plan=related, filters=request.GET)
    if revision is None and focused_plan:
        # Prefer the approved/current revision: opening a plan should show its
        # content first, with any draft one click away in the revision switcher.
        revision = focused_plan.current_revision or next(
            (
                r
                for r in revisions
                if r.plan_id == focused_plan.pk and r.state in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}
            ),
            None,
        )
    revisions = [r for r in revisions if focused_plan and r.plan_id == focused_plan.pk]
    for plan in plans:
        # Inside its own open draft, the out-of-force card has nothing to open (R10-PLAN-03).
        plan.draft_shown = (
            bool(revision)
            and revision.plan_id == plan.pk
            and revision.state in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}
        )
    if revision:
        revision.plan.visible_portfolio = portfolios.get(revision.plan_id)
    foundations = list(cycle.foundation_revisions.all())
    foundation_id = request.GET.get("foundation")
    pending_foundation = next((f for f in foundations if f.state != "READY"), None)
    if (
        not selected_id
        and not foundation_id
        and pending_foundation
        and not any(r.state in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"} for r in revisions)
    ):
        revision = None
    foundation = (
        revision.foundation
        if revision and (revision.foundation_id or selected_id)
        else next((f for f in foundations if f.state != "READY"), cycle.current_foundation)
    )
    if foundation_id:
        foundation = next((f for f in foundations if str(f.pk) == foundation_id), None)
        if foundation is None:
            raise Http404
        if revision and revision.foundation_id != foundation.pk:
            revision = None
    if not foundation or foundation.state in {
        PlanningFoundationState.PREPARATION_DRAFT,
        PlanningFoundationState.PREPARATION_RETURNED,
        PlanningFoundationState.PREPARATION_REVIEW,
    }:
        current_phase = "preparation"
    elif foundation.state in {
        PlanningFoundationState.DIAGNOSIS_DRAFT,
        PlanningFoundationState.INVENTORY_RETURNED,
        PlanningFoundationState.INVENTORY_REVIEW,
    }:
        current_phase = "needs"
    elif revision and revision.state == "APPROVED":
        current_phase = "execution"
    else:
        current_phase = "plan"
    tab = request.GET.get("tab", "overview" if revision and revision.state == "APPROVED" else current_phase)
    if tab not in dict(TABS):
        tab = "overview"
    section = request.GET.get(
        "section", "actions" if focused_plan and focused_plan.kind == ICTPlanKind.TACTICAL else "strategy"
    )
    if section not in dict(SECTIONS):
        section = "strategy"

    def url(t=tab, sec=None):
        return cycle_url(
            cycle,
            t,
            revision=revision,
            section=sec,
            foundation=foundation if not revision else None,
            plan=focused_plan,
            filters=request.GET,
        )

    open_draft_url = None
    if revision and revision.state == "APPROVED":
        open_draft = next(
            (r for r in revisions if r.state in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}),
            None,
        )
        if open_draft:
            open_draft_url = cycle_url(
                cycle,
                revision=open_draft,
                plan=focused_plan,
                filters=request.GET,
            )
    editable = bool(can_manage and revision and revision.state in {"DRAFT", "RETURNED"})
    campaign = getattr(foundation, "need_campaign", None) if foundation else None
    needs = (
        list(
            visible(
                campaign.needs.select_related("unit", "requester").prefetch_related(
                    "institutional_alignments__institutional_objective_version", "scores__criterion"
                ),
                user,
                cycle,
            )
        )
        if campaign
        else []
    )
    criteria = list(visible(foundation.priority_criteria.all(), user, cycle)) if foundation else []
    coordinated = domain.coordinator_units(user, cycle) if needs else set()
    # Organizational goals a need can still link: those of the foundation's guiding documents.
    objective_versions = (
        set(
            InstitutionalObjectiveVersion.objects.filter(
                document_revision__planning_sources__foundation=foundation
            ).values_list("pk", flat=True)
        )
        if needs
        else set()
    )
    contributor_checks = {}
    origins = {}
    if any(need.inventory_item_id for need in needs):
        from governance.services.planning_value import visible_demands

        origins = {
            demand.pk: demand
            for demand in visible_demands(user).filter(
                pk__in=[need.inventory_item_id for need in needs if need.inventory_item_id]
            )
        }
    for need in needs:
        need.ui_can_edit = False
        need.ui_can_submit = False
        need.ui_can_align = False
        need.ui_can_add_alignment = False
        # Rework after a return: same triage controls as a submitted need, just also
        # shown for a prior decision while the foundation is back for correction.
        need.ui_can_retriage = bool(
            can_manage
            and foundation.state == PlanningFoundationState.INVENTORY_RETURNED
            and need.state in {"ACCEPTED", "REJECTED", "MERGED"}
        )
        linked = {row.institutional_objective_version_id for row in need.institutional_alignments.all()}
        try:
            domain.ensure_need_alignment_editor(user, need)
            need.ui_can_align = True
            need.ui_can_add_alignment = bool(objective_versions - linked)
        except (PermissionDenied, ValidationError):
            pass
        if need.state in {"DRAFT", "RETURNED"} and domain.can_submit_need_for(
            user, need, coordinated=coordinated
        ):
            try:
                planning_access.ensure_need_campaign_collecting(campaign, need=need)
                if need.unit_id not in contributor_checks:
                    try:
                        domain.ensure_need_contributor(user, campaign, need.unit)
                        contributor_checks[need.unit_id] = True
                    except PermissionDenied:
                        contributor_checks[need.unit_id] = False
                if contributor_checks[need.unit_id]:
                    need.ui_can_submit = True
                    need.ui_can_edit = need.requester_id == user.pk
            except (PermissionDenied, ValidationError):
                pass
        scores = {score.criterion_id: score for score in need.scores.all()}
        need.ui_scores = [(criterion, scores.get(criterion.pk)) for criterion in criteria]
        need.ui_links = relation_links(need, user, cycle)
        need.ui_origin = origins.get(need.inventory_item_id)
        need.ui_alignments = visible(need.institutional_alignments.all(), user, cycle)
    issues = (
        domain.plan_content_issues(revision)
        if can_manage and revision and revision.foundation_id and revision.state in {"DRAFT", "RETURNED"}
        else []
    )
    objectives = (
        list(
            visible(
                m.ICTStrategicObjectiveVersion.objects.filter(
                    plan_revision=revision.strategic_plan_revision or revision
                ).prefetch_related("institutional_alignments__institutional_objective_version"),
                user,
                cycle,
            )
        )
        if revision
        else []
    )
    indicators = (
        list(visible(domain.applicable_indicator_commitments(revision), user, cycle)) if revision else []
    )
    for indicator in indicators:
        indicator.ui_key_result = indicator.key_result(user=user)
        objective = indicator.parent
        indicator.ui_objective = (
            objective
            if objective and visible(type(objective).objects.filter(pk=objective.pk), user, cycle).exists()
            else None
        )
    for objective in objectives:
        objective.ui_links = relation_links(objective, user, cycle)
        objective.ui_alignments = visible(objective.institutional_alignments.all(), user, cycle)
        objective.ui_health = health_indicators(objective, user, cycle)
        objective_tree(objective, revision, indicators, user, cycle)
    disposition_rows = domain.need_disposition_rows(revision, needs) if revision else []
    preparation_editable = can_manage and editable_foundation(foundation, "preparation")
    diagnosis_editable = can_manage and editable_foundation(foundation, "needs")
    groups = (
        content_groups(
            tab, foundation, user, cycle, preparation_editable if tab == "preparation" else diagnosis_editable
        )
        if tab in {"preparation", "needs"}
        else content_groups(section, revision, user, cycle, editable)
        if tab == "plan"
        else []
    )
    # A draft reminds of the earlier starts asked of its actions, beside them and in the next actions
    # (R11-PLAN-03).
    from work.planning import earlier_start_notices

    start_notices = (
        earlier_start_notices(revision, user, cycle)
        if editable and revision.plan.kind != ICTPlanKind.STRATEGIC
        else []
    )
    focused_action = None
    origin_risk = None
    for group in groups:
        for row in group["rows"] if group["kind"] == "action" else ():
            action = row["item"]
            row["notices"] = [notice for notice in start_notices if notice.action_id == action.pk]
            if str(action.pk) == request.GET.get("focus_action"):
                row["focused"] = True
                focused_action = action
    if focused_action and request.GET.get("source_risk"):
        from governance.services.risk_planning import action_origin

        origin_risk = action_origin(user, focused_action, request.GET["source_risk"])
    foundation_issues = []
    if preparation_editable:
        foundation_issues = domain.preparation_issues(foundation)
    elif diagnosis_editable:
        foundation_issues = domain.inventory_issues(foundation)
    foundation_decisions = list(foundation.decisions.all()) if foundation else []
    can_create_need = bool(
        campaign
        and campaign.state == "OPEN"
        and campaign.starts_on <= timezone.localdate() <= campaign.ends_on
        and domain.need_contributor_units(user, campaign).exists()
    )
    can_reopen_campaign = bool(
        can_manage
        and campaign
        and foundation.state == PlanningFoundationState.INVENTORY_RETURNED
        and campaign.state in {"CLOSED", "CONSOLIDATED"}
    )
    prep_recorders = recorders(user, cycle, cycle.preparation_body) if can_manage else []
    inventory_recorders = recorders(user, cycle, cycle.inventory_body) if can_manage else []
    final_recorders = (
        recorders(user, cycle, cycle.appraisal_body) if can_manage and cycle.appraisal_body_id else []
    )
    # The final approval needs someone too: say so before submitting, where its authority is changed.
    final_authority_url = (
        reverse("management:planning-authority", args=[revision.plan_id])
        + "?"
        + urlencode({"revision": revision.pk, "next": url("plan", "approvals")})
        if revision
        else ""
    )
    unstaffed_final_body = (
        revision.plan.approval_body
        if editable
        and final_recorders
        and revision.plan.approval_body_id
        and domain.final_stage_recorder(revision, user, final_recorders[0]) is None
        else None
    )
    if unstaffed_final_body:
        issues = [*issues, Issue(domain.final_body_message(revision.plan), url=final_authority_url)]
    from governance.services.publication import scoped_publications

    publications = scoped_publications(user).filter(
        resource_type="PLAN", resource_id__in=[p.pk for p in plans]
    )
    issue_links = []
    for message in issues:
        target = getattr(message, "section", None) or "approvals"
        # "preparation"/"needs" are top-level tabs; the other sections live inside "plan".
        destination = getattr(message, "url", None) or (
            url(target) if target in {"preparation", "needs"} else url("plan", target)
        )
        path, _, fragment = destination.partition("#")
        if getattr(message, "url", None):
            joiner = "&" if "?" in path else "?"
            path = f"{path}{joiner}return=readiness"
        fragment = getattr(message, "anchor", None) or fragment
        destination = f"{path}#{fragment}" if fragment else path
        issue_links.append((message, destination))
    overview_pending = [
        {"message": message, "owner": cycle.owner, "url": destination} for message, destination in issue_links
    ]
    overview_pending.extend(
        {
            "message": message,
            "owner": cycle.owner,
            "url": url("preparation" if preparation_editable else "needs"),
        }
        for message in foundation_issues
    )
    if campaign and campaign.state in {"OPEN", "CLOSED"}:
        for need in needs:
            if need.state in {"SUBMITTED", "RETURNED"}:
                overview_pending.append(
                    {
                        "message": f"{need.code}: "
                        + (
                            gettext("complete triage and alignment")
                            if need.state == PlanningNeedState.SUBMITTED
                            else gettext("correct and resend need")
                        ),
                        "owner": cycle.owner if need.state == PlanningNeedState.SUBMITTED else need.requester,
                        "url": url("needs") + f"#need-{need.pk}",
                    }
                )
    gate_recorders = (
        prep_recorders
        if preparation_editable
        else inventory_recorders
        if diagnosis_editable
        else final_recorders
        if editable
        else None
    )
    if can_manage and gate_recorders is not None and not gate_recorders:
        gate_body = (
            cycle.preparation_body
            if preparation_editable
            else cycle.inventory_body
            if diagnosis_editable
            else cycle.appraisal_body
        )
        overview_pending.append(
            {
                "message": gettext(
                    "No one in %(body)s can record the next decision: it needs an active member or chair with "
                    "approval permission in the cycle's units, other than the submitter."
                )
                % {"body": gate_body}
                if gate_body and not cycle.external_decisions
                else gettext_lazy(
                    "Select an eligible decision recorder; internal decisions require a recorder other than the submitter."
                ),
                "owner": gettext("Access and governing bodies administration"),
                "url": url(
                    "preparation" if preparation_editable else "needs" if diagnosis_editable else "plan",
                    "approvals",
                ),
            }
        )
    # Keep all issues visible, but lead with the signed-in person's own work when present.
    overview_pending.sort(key=lambda item: getattr(item["owner"], "pk", None) != user.pk)
    pending_periods = (
        revision.monitoring_periods.filter(
            state__in=["OPEN", "RETURNED", "REVIEW"], period_start__lte=timezone.localdate()
        ).order_by("due_date")
        if revision
        else []
    )
    sources = (
        list(
            visible(
                m.PlanningGuidingDocument.objects.filter(foundation=foundation).select_related(
                    "document_revision__document"
                ),
                user,
                cycle,
            )
        )
        if foundation
        else []
    )
    for source in sources:
        source.ui_stale = (
            source.document_revision.document.current_revision_id != source.document_revision_id
            or bool(
                source.document_revision.effective_to
                and source.document_revision.effective_to < timezone.localdate()
            )
        )
        source.ui_affected_objectives = [
            objective
            for objective in objectives
            if any(
                a.institutional_objective_version.document_revision_id == source.document_revision_id
                for a in objective.institutional_alignments.all()
            )
        ]
    from governance.services.planning_solutions import visible as visible_solutions

    returned = m.PlanningDecision.objects.filter(outcome="RETURNED").select_related("recorded_by")
    deliberations = None
    if revision and tab == "plan" and section == "approvals":
        decisions = list(
            revision.decisions.select_related("body", "recorded_by", "submitted_by").order_by(
                "created_at", "pk"
            )
        )
        gates = {
            decision.gate
            for decision in decisions
            if decision.outcome == "APPROVED" and decision.snapshot_hash == revision.content_hash
        }
        appraisal = revision.state == "APPRAISAL"
        deliberations = {
            "decisions": decisions,
            "completed": len(gates & {m.PlanningGate.COMMITTEE_APPRAISAL, m.PlanningGate.FINAL_DRAFT}),
            "stage": (m.PlanningGate.COMMITTEE_APPRAISAL if appraisal else m.PlanningGate.FINAL_DRAFT).label,
            "body": cycle.appraisal_body if appraisal else revision.plan.approval_body,
            "appraisal": next(
                (
                    d
                    for d in reversed(decisions)
                    if d.gate == m.PlanningGate.COMMITTEE_APPRAISAL
                    and d.outcome == "APPROVED"
                    and d.snapshot_hash == revision.content_hash
                ),
                None,
            ),
        }
    tactical_resources = None
    latest_approved_period = None
    budget_by_year = {}
    if revision and tab == "plan" and section == "resources":
        restricted = planning_access.can_view_cycle(user, cycle, restricted=True)
        tactical_resources = planning_tactical.resources_panels(
            revision,
            restricted=restricted,
            level=_spend_level(request),
            contracts=scope_queryset(m.Contract.objects.all(), user),
        )
        latest_approved_period = (
            revision.monitoring_periods.filter(state="APPROVED").order_by("-period_end", "-pk").first()
        )
        for row in tactical_resources["execution"] or ():
            year = row["fiscal_year"]
            budget_by_year[year] = budget_by_year.get(year, Decimal(0)) + row["executed"]
        for row in tactical_resources["budget_classes"]["years"]:
            row["executed"] = budget_by_year.get(row["year"]) if latest_approved_period else None
    return {
        "deliberations": deliberations,
        "focused_action": focused_action,
        "origin_risk": origin_risk,
        "need_summary": [
            (label, sum(need.state == state for need in needs))
            for state, label in PlanningNeedState.choices
            if any(need.state == state for need in needs)
        ]
        if tab == "needs"
        else [],
        "latest_approved_period": latest_approved_period,
        "plan_actions_url": url("plan", "actions") + "#planning-section-content",
        "plan_monitoring_url": url("execution"),
        # Why a draft came back, shown where its next step is taken rather than only in the history.
        "plan_return": returned.filter(plan_revision=revision).order_by("-created_at").first()
        if revision and revision.state == "RETURNED"
        else None,
        "foundation_return": returned.filter(foundation=foundation).order_by("-created_at").first()
        if foundation
        and foundation.state
        in {PlanningFoundationState.PREPARATION_RETURNED, PlanningFoundationState.INVENTORY_RETURNED}
        else None,
        "planning_solutions": visible_solutions(user).filter(plan_revision=revision) if revision else [],
        "tactical_notices": tactical_supersession_notices(revision, user, cycle)
        if revision and tab == "plan" and section == "approvals"
        else [],
        "start_notices": start_notices,
        "need_notices": unsolved_need_notices(revision, user, cycle)
        if editable
        and revision.foundation_id
        and revision.plan.kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
        else [],
        "derivable_solutions": derivable_solutions(user, revision)
        if editable and section == "solutions" and managers(user, cycle, action="create")
        else [],
        "solution_choices": (
            revision.snapshot.get(
                "restricted" if planning_access.can_view_cycle(user, cycle, restricted=True) else "internal",
                {},
            ).get("solution_choices", [])
            if revision and revision.state not in {"DRAFT", "RETURNED"}
            else plan_solution_choices(
                revision, restricted=planning_access.can_view_cycle(user, cycle, restricted=True)
            )
            if revision
            else []
        ),
        "resource_position": resource_position(
            revision, restricted=planning_access.can_view_cycle(user, cycle, restricted=True)
        )
        if revision
        else [],
        "initiative_portfolio": planning_tactical.portfolio_by_initiative(
            revision, restricted=planning_access.can_view_cycle(user, cycle, restricted=True)
        )
        if revision and section == "actions" and revision.plan.kind != ICTPlanKind.STRATEGIC
        else [],
        "tactical_resources": tactical_resources,
        "overview_pending": overview_pending,
        "pending_periods": pending_periods,
        "overdue_periods": [period for period in pending_periods if period.is_overdue],
        "publications": publications,
        "issue_links": issue_links,
        "inherited_links": inherited_links(revision, user)
        if can_manage and revision and revision.state in {"DRAFT", "RETURNED"}
        else [],
        "cycle": cycle,
        "foundation": foundation,
        "foundations": foundations,
        "revision": revision,
        "revisions": revisions,
        "open_draft_url": open_draft_url,
        "in_force_execution_url": cycle_url(
            cycle,
            "execution",
            revision=focused_plan.current_revision,
            plan=focused_plan,
            filters=request.GET,
        )
        if focused_plan and focused_plan.current_revision_id
        else None,
        # The base on its own (as the inventory's approval opens it) leads to the drafts in preparation (R9-PLAN-03).
        "base_drafts": [
            Issue(
                gettext("Revision %(revision)s of %(plan)s is in preparation: open it.")
                % {"revision": draft.revision, "plan": draft.plan.code},
                url=cycle_url(cycle, revision=draft, filters=request.GET),
            )
            for draft in drafts
        ]
        if revision is None and foundation
        else [],
        "plans": [p for p in plans if focused_plan and p.pk == focused_plan.pk],
        "out_of_force_plan": next(
            (p for p in plans if p.out_of_force and focused_plan and p.pk == focused_plan.pk), None
        ),
        # Next steps once the base is approved: draft a plan never approved, then the tactical plans.
        "draft_plan": next(
            (
                p
                for p in plans
                if focused_plan
                and p.pk == focused_plan.pk
                and can_manage
                and foundation
                and foundation.state == PlanningFoundationState.READY
                and not p.has_open_revision
                and not p.current_revision_id
                # A tactical plan details an approved strategic plan.
                and (
                    p.kind != ICTPlanKind.TACTICAL
                    or any(q.kind == ICTPlanKind.STRATEGIC and q.current_revision_id for q in plans)
                )
            ),
            None,
        ),
        "tactical_missing": bool(
            can_manage
            and cycle.mode == m.PlanningMode.SEPARATE
            and focused_plan
            and focused_plan.kind == ICTPlanKind.STRATEGIC
            and focused_plan.current_revision_id
            and not any(p.kind == ICTPlanKind.TACTICAL for p in plans)
        ),
        # Once the strategy is approved, its overview leads to the tactical plans still to be approved.
        "tactical_pending": [p for p in plans if p.kind == ICTPlanKind.TACTICAL and not p.current_revision_id]
        if can_manage
        and focused_plan
        and focused_plan.kind == ICTPlanKind.STRATEGIC
        and revision
        and revision.state == "APPROVED"
        else [],
        "focused_plan": focused_plan,
        "related_plans": related_plans,
        "planning_list_url": reverse("management:planning-list")
        + "?"
        + urlencode(
            [
                (k, v)
                for k in request.GET
                if k in {"q", "cycle", "year", "state", "focus"}
                for v in request.GET.getlist(k)
                if v
            ]
        ),
        "list_filters": [
            (k, v)
            for k in request.GET
            if k in {"q", "cycle", "year", "state", "focus"}
            for v in request.GET.getlist(k)
            if v
        ],
        "planning_context_query": urlencode(
            {
                **{
                    k: v
                    for k, v in request.GET.lists()
                    if k in {"q", "cycle", "year", "state", "focus"} and v
                },
                **({"plan": str(focused_plan.pk)} if focused_plan else {}),
                **({"revision": str(revision.pk)} if revision else {}),
            },
            doseq=True,
        ),
        "workspace_title": gettext("IT planning"),
        "linked_strategy_url": cycle_url(
            cycle, revision=revision.strategic_plan_revision, filters=request.GET
        )
        if revision and revision.strategic_plan_revision_id
        else None,
        "tab": tab,
        "current_phase": current_phase,
        "section": section,
        "palette_url": url(tab, section if tab == "plan" else None),
        "phase_links": [(k, label, url(k)) for k, label in TABS],
        "section_links": [(k, label, url("plan", k) + "#planning-section-content") for k, label in SECTIONS],
        "section_label": dict(SECTIONS)[section],
        "resources_url": url("plan", "resources"),
        "can_manage": can_manage,
        # Submitting and withdrawing a plan revision require the publish action.
        "can_submit": can_manage and managers(user, cycle, action="publish"),
        "can_discard": editable and managers(user, cycle, action="delete"),
        "editable": editable,
        "preparation_editable": preparation_editable,
        "diagnosis_editable": diagnosis_editable,
        "triage_actions": (
            ("return", gettext("Return")),
            ("reject", gettext("Reject")),
            ("merge", gettext("Merge")),
        ),
        "campaign": campaign,
        "campaign_contributors": [
            person for person in domain.need_campaign_contributors(campaign) if person.pk != user.pk
        ]
        if campaign and can_manage
        else [],
        "campaign_team_url": url("preparation"),
        "needs": needs,
        "can_export_planning": bool(revision and can_export_planning(user, plan=revision.plan)),
        "criteria": criteria,
        "can_create_need": can_create_need,
        "can_reopen_campaign": can_reopen_campaign,
        # Consolidation waits for these (consolidate_need_campaign); say so only while some remain.
        "campaign_outstanding": bool(
            campaign
            and campaign.state == "CLOSED"
            and campaign.needs.filter(state__in=["SUBMITTED", "RETURNED"]).exists()
        ),
        "campaign_open_issue": domain.campaign_open_issue(campaign)
        if can_manage and campaign and (campaign.state == "DRAFT" or can_reopen_campaign)
        else "",
        "can_score_needs": bool(
            campaign
            and campaign.state in {"CLOSED", "CONSOLIDATED"}
            and foundation.state
            in {PlanningFoundationState.DIAGNOSIS_DRAFT, PlanningFoundationState.INVENTORY_RETURNED}
            and managers(user, cycle, action="execute")
        ),
        "can_add_default_criteria": bool(
            foundation
            and foundation.state
            in {PlanningFoundationState.DIAGNOSIS_DRAFT, PlanningFoundationState.INVENTORY_RETURNED}
            and not foundation.priority_criteria.exists()
            and managers(user, cycle, action="execute")
            and managers(user, cycle, action="create")
        ),
        "campaign_extend_min": (
            max(campaign.ends_on + timedelta(days=1), timezone.localdate()) if campaign else None
        ),
        "groups": groups,
        "issues": issues,
        "coverage_warnings": coverage_warnings(revision, user) if revision else [],
        "objectives": objectives,
        "indicators": indicators,
        "disposition_rows": disposition_rows,
        "needs_disposition_pending": any(_destination_needs_attention(row) for row in disposition_rows),
        "team_editable": can_manage and cycle.team_editable(),
        "team_members": visible(
            cycle.team_memberships.filter(active=True).select_related("user", "unit"), user, cycle
        ),
        "guiding_documents": sources,
        "foundation_issues": foundation_issues,
        "foundation_decisions": foundation_decisions,
        "prep_recorders": prep_recorders,
        "inventory_recorders": inventory_recorders,
        "final_recorders": final_recorders,
        "unstaffed_final_body": unstaffed_final_body,
        "final_authority_url": final_authority_url,
        "can_approve": planning_access._has_cycle_capability(
            user,
            cycle,
            CapabilityCode.PLANNING_MANAGE if cycle.external_decisions else CapabilityCode.PLANNING_APPROVE,
        ),
        "can_publish": any(
            planning_access._has_cycle_capability(
                user, cycle, CapabilityCode.PUBLICATIONS_PREPARE, action=action
            )
            for action in ("create", "update")
        ),
        "plan_url": url("plan", "approvals"),
        "needs_url": url("needs"),
        "preparation_url": url("preparation"),
        "can_view_restricted": planning_access.can_view_cycle(user, cycle, restricted=True),
    }


def monitoring_targets(period, kind, user, *, editable_only=False, action="update"):
    revision = period.plan_revision
    cycle = revision.plan.cycle
    models = {
        "objective": m.ICTStrategicObjectiveVersion,
        "action": m.PlanningAction,
        "personnel": m.PlanningPersonnelAction,
        "budget": m.PlanningBudgetItem,
        "risk": m.PlanningRisk,
    }
    queryset = (
        domain.applicable_indicator_commitments(revision)
        if kind == "indicator"
        else models[kind].objects.filter(plan_revision=revision)
    )
    queryset = visible(queryset, user, cycle)
    if editable_only:
        ids = [
            item.pk
            for item in queryset
            if domain.can_update_monitoring_item(
                user, cycle, owner_id=monitoring_owner(item, kind), action=action
            )
        ]
        queryset = queryset.filter(pk__in=ids)
    return queryset


def monitoring_owner(item, kind):
    if kind == "indicator":
        return item.indicator.owner_id
    if kind == "budget":
        return item.action.owner_id if item.action_id else item.plan_revision.plan.cycle.owner_id
    return item.owner_id


def monitoring_context(period, *, mine=False):
    params = {"revision": str(period.plan_revision_id), "plan": str(period.plan_revision.plan_id)}
    if mine:
        params["mine"] = "1"
    return params


def monitoring_workspace(period, user, *, mine=False):
    from governance.services import pdca, planning_tactical
    from governance.services.contracts import item_totals
    from governance.services.planning_value import execution_evidence, logged_effort
    from work.planning import project_references

    cycle = period.plan_revision.plan.cycle
    context = monitoring_context(period, mine=mine)
    visible_budget = [budget.pk for budget in monitoring_targets(period, "budget", user)]
    # A submitted report shows what it froze, the same for every reader; an open one, the ledger the reader sees.
    frozen = (
        {row["budget_item_id"]: row for row in planning_tactical.period_contract_budget(period)}
        if period.state in {"REVIEW", "APPROVED"}
        else None
    )

    def ledger(budget):
        if frozen is None:
            return item_totals(budget, until=period.period_end, user=user)
        row = frozen.get(str(budget.pk), {})
        return {key: Decimal(str(row.get(key, 0))) for key in ("committed", "settled", "paid")}

    groups = []
    pending_count = 0
    recorded_count = 0
    previous_period = (
        period.plan_revision.monitoring_periods.filter(state="APPROVED", period_end__lt=period.period_end)
        .order_by("-period_end", "-pk")
        .first()
    )
    for kind, label, relation, field in (
        ("objective", gettext("Objectives"), "objective_updates", "objective_version"),
        ("action", gettext("Actions"), "action_updates", "action"),
        ("personnel", gettext("Staff"), "personnel_updates", "personnel_action"),
        ("indicator", gettext("Indicators"), "indicator_measurements", "commitment"),
        ("budget", gettext("Budget"), "budget_updates", "budget_item"),
        ("risk", gettext("Risks"), "risk_updates", "risk"),
    ):
        updates = {getattr(x, field + "_id"): x for x in getattr(period, relation).all()}
        approved_updates = (
            {getattr(x, field + "_id"): x for x in getattr(previous_period, relation).all()}
            if previous_period
            else {}
        )
        rows = []
        exempt = domain.exempt_monitoring_actions(period) if kind == "action" else {}
        targets = list(monitoring_targets(period, kind, user))
        if kind == "indicator":
            # Indicators measured every N periods (e.g. annual) are not expected in the others.
            not_due = gettext("not due in this period; the indicator is measured less often")
            due = {commitment.pk for commitment in domain.due_indicator_commitments(period)}
            exempt = {item.pk: not_due for item in targets if item.pk not in due}
        owner_ids = {oid for item in targets if (oid := monitoring_owner(item, kind)) is not None}
        owners_by_id = get_user_model().objects.in_bulk(owner_ids) if owner_ids else {}
        visible_tasks = None
        if kind == "action" and targets:
            from work.permissions import task_queryset_for_user

            visible_tasks = task_queryset_for_user(user)
        for item in targets:
            update = updates.get(item.pk)
            required = kind in {"objective", "action", "indicator"} and item.pk not in exempt
            pending_count += required and update is None
            recorded_count += update is not None
            owner_id = monitoring_owner(item, kind)
            editable = (
                kind != "budget"
                and period.state in {"OPEN", "RETURNED"}
                and domain.can_update_monitoring_item(
                    user, cycle, owner_id=owner_id, action="update" if update else "create"
                )
            )
            if mine and (owner_id != user.pk or update):
                continue
            url = (
                reverse("management:planning-monitoring-update-edit", args=[period.pk, kind, update.pk])
                if update
                else reverse("management:planning-monitoring-update-create", args=[period.pk, kind])
                + "?target="
                + str(item.pk)
            )
            url += ("&" if "?" in url else "?") + urlencode(context)
            action_projects = list(project_references(item, user)) if kind == "action" else []
            evidence = (
                execution_evidence(user, item, projects=action_projects, visible_tasks=visible_tasks)
                if kind == "action"
                else []
            )
            rows.append(
                {
                    "item": item,
                    "title": (
                        f"{getattr(item, 'code', '')} — {getattr(item, 'title', '')}"
                        if hasattr(item, "title")
                        else f"{item.category} · {item.fiscal_year}"
                        if kind == "budget"
                        else str(item)
                    ),
                    "owner": owners_by_id.get(owner_id),
                    "update": update,
                    "exempt_reason": exempt.get(item.pk, ""),
                    "official": update if period.state == "APPROVED" else approved_updates.get(item.pk),
                    "editable": editable,
                    "url": url,
                    "projects": action_projects,
                    "delivery_evidence": evidence,
                    "logged_effort": logged_effort(evidence, item.estimated_person_days)
                    if kind == "action"
                    else None,
                    # Money beside effort: the action's budget and what contracts charged, to the period end.
                    "contract_budget": [
                        {"item": budget, **ledger(budget)}
                        for budget in item.budget_items.filter(pk__in=visible_budget).order_by(
                            "fiscal_year", "category"
                        )
                    ]
                    if kind == "action"
                    else [],
                    # Budget items show what the ledger charged them, to the period end.
                    "ledger": ledger(item) if kind == "budget" else None,
                    "kr": (
                        item.key_result(update.measurement, today=period.period_end)
                        if kind == "indicator" and update
                        else None
                    ),
                }
            )
        groups.append(
            {
                "kind": kind,
                "title": label,
                # Waived items are not due this period, so they do not make their group required.
                "required": kind in {"objective", "action", "indicator"}
                and any(not row["exempt_reason"] for row in rows),
                "rows": rows,
                "can_carry_over": (
                    kind == "action"
                    and period.state in {"OPEN", "RETURNED"}
                    and any(row["editable"] and not row["update"] and row["official"] for row in rows)
                ),
            }
        )
    can_monitor = can_review = False
    try:
        domain.ensure_cycle_monitor(user, cycle, action="publish")
        can_monitor = True
    except PermissionDenied:
        pass
    try:
        domain.ensure_cycle_monitor(user, cycle)
        can_review = True
    except PermissionDenied:
        pass

    revision = period.plan_revision
    restricted = planning_access.can_view_cycle(user, cycle, restricted=True)
    reported = revision.monitoring_periods.filter(
        Q(state="APPROVED", period_end__lte=period.period_end) | Q(pk=period.pk)
    )
    # Read-only: tactical/operational progress is computed from their KPIs, never reported directly.
    objective_progress = [
        {
            "objective": tactical,
            "progress": tactical.progress(period),
            "operational": [
                {"objective": operational, "progress": operational.progress(period)}
                for operational in visible(tactical.operational_objectives.all(), user, cycle)
            ],
        }
        for tactical in visible(
            m.PlanningTacticalObjective.objects.filter(plan_revision=revision), user, cycle
        )
    ]
    can_approve = planning_access._has_cycle_capability(
        user,
        cycle,
        CapabilityCode.PLANNING_MANAGE if cycle.external_decisions else CapabilityCode.PLANNING_APPROVE,
    )
    from core.forms import person_label
    from core.localization import format_date
    from core.permissions import has_action_capability
    from governance.services.financial_access import WRITE_ROLES

    missing_analyses = (
        [
            (
                action,
                reverse("management:planning-review-create", args=[revision.pk, period.pk])
                + f"?action={action.pk}"
                if can_review
                else "",
            )
            for action in visible(pdca.missing_analyses(period), user, cycle)
        ]
        if period.state in {"OPEN", "RETURNED"}
        else []
    )
    monitoring_url = reverse("management:planning-monitoring-detail", args=[period.pk])
    any_row_editable = any(row["editable"] for group in groups for row in group["rows"])
    coordinator = person_label(cycle.owner)
    workflow_steps = (
        gettext_lazy("Returned") if period.state == "RETURNED" else gettext_lazy("Open"),
        gettext_lazy("In review"),
        gettext_lazy("Approved"),
    )
    if period.state == "APPROVED":
        next_action = {"action": gettext("Period results approved"), "responsible": "", "step": 3}
    elif period.state == "REVIEW":
        recorder_label = (
            person_label(period.decision_recorder)
            if period.decision_recorder_id
            else gettext("Approving authority")
        )
        if can_approve and period.decision_recorder_id == user.pk:
            next_action = {
                "action": gettext("Monitoring report"),
                "responsible": recorder_label,
                "viewer_decides": True,
                "decide_url": reverse("management:planning-monitoring-decide", args=[period.pk]),
                "step": 2,
            }
        else:
            next_action = {
                "action": gettext("Awaiting deliberation on the monitoring report."),
                "responsible": recorder_label,
                "can_act": False,
                "step": 2,
            }
    elif pending_count:
        next_action = {
            "action": gettext("Record the pending monitoring updates before closing the period."),
            "responsible": coordinator,
            "step": 1,
            **(
                {
                    "action_label": gettext("See pending updates"),
                    "action_url": f"{monitoring_url}#monitoring-missing",
                }
                if can_monitor or any_row_editable
                else {"can_act": False}
            ),
        }
    elif missing_analyses:
        next_action = {
            "action": gettext("Record the required PDCA management reviews before closing the period."),
            "responsible": person_label(user) if can_review else coordinator,
            "step": 1,
            **(
                {
                    "action_url": reverse("management:planning-pdca", args=[revision.pk])
                    + f"?period={period.pk}"
                }
                if can_review
                else {"can_act": False}
            ),
        }
    elif period.state == "OPEN" and not period.has_ended:
        next_action = {
            "action": gettext(
                "The period remains open until %(end)s; record updates and PDCA reviews before closing."
            )
            % {"end": format_date(period.period_end)},
            "responsible": coordinator,
            "step": 1,
            **({} if can_monitor else {"can_act": False}),
        }
    elif can_monitor:
        next_action = {
            "action": gettext("All required updates are in: close the period and submit for approval."),
            "responsible": person_label(user),
            "step": 1,
        }
    else:
        next_action = {
            "action": gettext("Awaiting monitoring submission by the coordination."),
            "responsible": coordinator,
            "can_act": False,
            "step": 1,
        }
    return {
        "period": period,
        "objective_progress": objective_progress,
        "budget_execution": planning_tactical.budget_execution(
            revision, restricted=restricted, periods=reported
        ),
        "service_levels": planning_tactical.service_levels(revision, user, restricted=restricted),
        "monitoring_groups": groups,
        "mine": mine,
        "can_monitor": can_monitor,
        "can_view_restricted": planning_access.can_view_cycle(user, cycle, restricted=True),
        "can_approve": can_approve,
        "can_record_finance_entry": any(has_action_capability(user, role, "create") for role in WRITE_ROLES),
        "recorders": recorders(user, cycle, cycle.final_body) if can_monitor else [],
        "can_manage": managers(user, cycle),
        "navigation_plan": revision.plan,
        "navigation_period_label": f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}",
        "back_url": cycle_url(cycle, "execution", revision=period.plan_revision),
        "monitoring_context": context,
        "monitoring_query": urlencode(context),
        "monitoring_pending": bool(pending_count),
        "monitoring_pending_count": pending_count,
        "monitoring_recorded_count": recorded_count,
        "previous_period": previous_period,
        "next_action": next_action,
        "workflow_steps": workflow_steps,
        # Linked only for whom the review form admits (pdca_views.review_edit).
        "missing_analyses": missing_analyses,
    }


def planning_form_sections(form):
    from governance.pdca_models import PlanningImprovementProposal

    if isinstance(form.instance, PlanningImprovementProposal):
        decision = [form[name] for name in ("disposition", "rationale", "action") if name in form.fields]
        metadata = [field for field in form if field.name not in {"disposition", "rationale", "action"}]
        return [
            {"title": gettext_lazy("Decision and rationale"), "fields": decision, "secondary": False},
            {
                "title": gettext_lazy("Links and additional information"),
                "fields": metadata,
                "secondary": True,
            },
        ]
    optional_names = {
        "services",
        "products",
        "applications",
        "configuration_items",
        "processes",
        "contracts",
        "governance_risks",
        "linked_indicators",
        "theme",
        "sort_order",
        "funding_source",
        "notes",
        "terms_and_abbreviations",
    }
    main, optional = [], []
    for field in form:
        (optional if field.name in optional_names and not field.field.required else main).append(field)
    result = [{"title": gettext_lazy("Main data"), "fields": main, "secondary": False}]
    if optional:
        result.append(
            {"title": gettext_lazy("Links and additional information"), "fields": optional, "secondary": True}
        )
    return result


def execution_panel(user, cycles, *, today=None) -> dict | None:
    """Execution health of the current plans, from each plan's latest approved monitoring period.

    Counts only the actions, objectives and budget items the user may see in each cycle.
    """

    from governance.services import planning_tactical

    today = today or timezone.localdate()
    statuses = {value: 0 for value in m.PlanningActionStatus.values}
    overdue = 0
    progress = []
    planned = executed = Decimal("0")
    plans = 0
    closed = {m.PlanningActionStatus.COMPLETED, m.PlanningActionStatus.CANCELLED}
    restricted_by_cycle = {}

    def seen(queryset, cycle):
        # can_view_cycle costs queries; ask once per cycle, not once per list.
        if cycle.pk not in restricted_by_cycle:
            restricted_by_cycle[cycle.pk] = planning_access.can_view_cycle(user, cycle, restricted=True)
        return planning_access._visible(queryset, public=False, restricted=restricted_by_cycle[cycle.pk])

    for plan in m.ICTPlan.objects.filter(cycle__in=cycles, current_revision__isnull=False).select_related(
        "cycle", "current_revision"
    ):
        revision, cycle = plan.current_revision, plan.cycle
        # A revision keeps the history its predecessors approved until it approves its own periods.
        chain = domain.revision_chain(revision)
        period = (
            m.PlanningMonitoringPeriod.objects.filter(plan_revision_id__in=chain, state="APPROVED")
            .order_by("-period_end")
            .first()
        )
        if period is None:
            continue
        plans += 1
        action_map = domain.chain_action_map(revision, chain)
        actions = list(seen(m.PlanningAction.objects.filter(plan_revision=revision), cycle))
        latest = {
            action_id: update.status
            for action_id, update in domain.approved_action_updates(
                revision, chain=chain, actions=action_map, period_end__lte=period.period_end
            ).items()
        }
        for action in actions:
            status = latest.get(action.pk, m.PlanningActionStatus.PLANNED)
            statuses[status] += 1
            if action.planned_end < today and status not in closed:
                overdue += 1
        progress += list(
            period.objective_updates.filter(
                objective_version__objective__in=seen(
                    m.ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision), cycle
                ).values("objective")
            ).values_list("progress_percent", flat=True)
        )
        # Tactical plans detail the strategy's budget envelopes; count each amount once, as finance does.
        # The same figures as the plan's Resources tab, for the year.
        if plan.kind != ICTPlanKind.STRATEGIC:
            for row in planning_tactical.budget_execution(
                revision, restricted=restricted_by_cycle[cycle.pk], chain=chain, actions=action_map
            ):
                if row["fiscal_year"] == today.year:
                    planned += row["planned"]
                    executed += row["executed"]
    if not plans:
        return None
    return {
        "plans": plans,
        "statuses": [
            {"key": key, "label": m.PlanningActionStatus(key).label, "count": count}
            for key, count in statuses.items()
        ],
        "overdue": overdue,
        "objective_progress": round(sum(progress) / len(progress)) if progress else None,
        "budget_planned": planned,
        "budget_executed": executed,
        "budget_percent": round(executed * 100 / planned) if planned else None,
        "fiscal_year": today.year,
    }
