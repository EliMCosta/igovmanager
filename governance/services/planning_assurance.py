"""Plan-bound technical evidence, budget authority and procurement gates."""

from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.issues import Issue
from core.localization import format_money, localized_choice_label
from core.models import CapabilityCode
from core.permissions import has_action_capability
from core.review import notify, record_transition, request_subject, settle_requests
from governance import models as m
from governance.models import ICTPlanKind, PlanningMode
from governance.services import architecture as arch
from governance.services import planning_access, planning_solutions
from governance.services.planning_access import editable, team
from governance.services.planning_solutions import related as solution_related
from governance.services.planning_solutions import visible as visible_solutions
from governance.services.planning_value import related as value_related
from governance.services.planning_value import require, solution_snapshot, visible
from governance.services.scoped_records import apply_scoped_values
from work.models import TaskStatus
from work.project_services import lock_graph

DIMENSIONS = {
    "alternative_reuse": gettext_lazy("Alternative: reuse an existing catalog solution"),
    "alternative_process": gettext_lazy("Alternative: improve the business process"),
    "alternative_adapt": gettext_lazy("Alternative: adapt an existing solution"),
    "alternative_build": gettext_lazy("Alternative: develop a solution"),
    "alternative_buy": gettext_lazy("Alternative: acquire a solution"),
    "alternative_partner": gettext_lazy("Alternative: partnership and counterpart commitments"),
    "alternative_no_change": gettext_lazy("Alternative: maintain the current situation"),
    "architecture": gettext_lazy("Architecture, integrations and impact"),
    "capacity": gettext_lazy("Effort, capacity, skills and schedule"),
    "cost": gettext_lazy("Lifecycle costs on the same comparison horizon"),
    "risk": gettext_lazy("Risks and treatment"),
    "security": gettext_lazy("Security and privacy"),
    "accessibility": gettext_lazy("Accessibility and interoperability"),
    "continuity": gettext_lazy("Continuity and recovery"),
    "contracts": gettext_lazy("Existing contracts, licenses and exit conditions"),
    "outcomes": gettext_lazy("Baseline, target, accountable owner and evaluation date"),
}


def visible_assessments(actor):
    cycles = planning_access.scoped_planning_cycles(actor)
    # One visibility check per cycle with assessments, not per assessment (R15 review).
    allowed = [
        cycle.pk
        for cycle in cycles.filter(
            pk__in=m.PlanningSolutionAssessment.objects.values("plan_revision__plan__cycle")
        )
        if planning_access.can_view_cycle(actor, cycle, restricted=True)
    ]
    rows = m.PlanningSolutionAssessment.objects.filter(plan_revision__plan__cycle__in=allowed).select_related(
        "plan_revision__plan__cycle"
    )

    rows = rows.filter(
        Q(solution__in=visible_solutions(actor))
        | Q(solution__isnull=True, demand__in=planning_access.visible_demands(actor))
    )
    # Do not leak frozen evidence when access to one of its source records was withdrawn.
    for name in ("elements", "contracts", "risks", "controls", "continuity_plans", "projects"):
        model = m.PlanningSolutionAssessment._meta.get_field(name).related_model
        rows = rows.exclude(**{f"{name}__in": model.objects.exclude(pk__in=related(actor, model))})
    rows = rows.exclude(
        scenario__in=m.ArchitectureScenario.objects.exclude(
            pk__in=arch.visible(actor, m.ArchitectureScenario)
        )
    )
    return rows.distinct()


def can_read_evidence(actor, revision):
    if (
        revision.solution_assessments.filter(
            Q(solution__analysis_level="COMPLETE") | Q(solution__isnull=True)
        ).exists()
        or revision.architecture_scenarios.exists()
    ):
        try:
            arch.require_module()
        except PermissionDenied:
            return False
    return not (
        revision.solution_assessments.exclude(pk__in=visible_assessments(actor)).exists()
        or revision.architecture_scenarios.exclude(
            pk__in=arch.visible(actor, m.ArchitectureScenario)
        ).exists()
    )


def related(actor, model):
    if model is m.PlanningBudgetItem:
        return model.objects.filter(action__in=related(actor, m.PlanningAction))
    if model is m.PlanningOperationalHandover:
        rows = model.objects.filter(action__in=related(actor, m.PlanningAction))
        return rows.exclude(service__in=m.Service.objects.exclude(pk__in=related(actor, m.Service)))
    if model in {m.PlanningSolution, m.PlanningNeed, m.PlanningGoal}:
        return solution_related(actor, model)
    if model is m.PlanningSolutionAssessment:
        return visible_assessments(actor)
    if model in {entry[0] for entry in arch.RESOURCES.values()} or model is m.ICTPlanRevision:
        return arch.related(actor, model)
    if model in {m.PlanningDemand, m.PlanningSolutionOption, m.PlanningProcurement}:
        return visible(actor, model)
    if model is m.ReferenceValue:
        # Managed selection lists are a shared catalog: the referencing model checks the list kind and
        # forms offer only active values, while a record keeps the value it already has.
        return model.objects.all()
    from governance.service_management_api import related_queryset

    return related_queryset(actor, model)


@transaction.atomic
def save_handover(actor, instance, values):
    arch.lock()
    lock_graph()
    if not instance._state.adding:
        instance = m.PlanningOperationalHandover.objects.select_for_update().get(pk=instance.pk)
        if not related(actor, type(instance)).filter(pk=instance.pk).exists():
            raise PermissionDenied
    if set(values) - set(arch.editable_fields(type(instance))):
        raise ValidationError(_("Unsupported or derived fields."))
    apply_scoped_values(actor, instance, values, related)
    instance.action = (
        m.PlanningAction.objects.select_for_update()
        .select_related("plan_revision__plan__cycle")
        .get(pk=instance.action_id)
    )
    planning_access.ensure_cycle_manager(actor, instance.action.plan_revision.plan.cycle)
    if instance.action.plan_revision.state != "APPROVED":
        raise ValidationError(_("Operational handover requires an approved action."))
    instance.save()
    record_transition(instance, actor, "HANDOVER_SAVE")
    from governance.services.grc_work import pending_task

    title = format_lazy("{}: {}", gettext_lazy("Operational handover"), instance.action.code)
    link = reverse("management:planning-handover", args=[instance.action_id])
    pending_task(
        instance,
        assignee=instance.owner,
        title=title,
        url=link,
        unit_id=instance.action.execution_unit_id,
    )
    notify(
        instance.owner,
        key=f"planning-handover:{instance.pk}:{instance.owner.pk}",
        title=title,
        message=gettext_lazy("The operational owner must accept the handover."),
        link=link,
        about=instance,
    )
    return instance


@transaction.atomic
def accept_handover(actor, instance):
    arch.lock()
    lock_graph()
    instance = (
        m.PlanningOperationalHandover.objects.select_for_update()
        .select_related("action__plan_revision__plan__cycle")
        .get(pk=instance.pk)
    )
    if instance.accepted_at:
        raise ValidationError(_("An accepted handover and its action identity are immutable."))
    if not related(actor, type(instance)).filter(pk=instance.pk).exists() or instance.owner_id != actor.pk:
        raise PermissionDenied(_("The operational owner must accept the handover."))
    if instance.service_id:
        if not has_action_capability(
            actor, CapabilityCode.SERVICES_MANAGE, "execute", unit_id=str(instance.service.unit_id)
        ):
            raise PermissionDenied
    else:
        planning_access.ensure_cycle_manager(
            actor, instance.action.plan_revision.plan.cycle, action="execute"
        )
    if instance.task_id and instance.task.status != TaskStatus.DONE:
        raise ValidationError(_("Complete the linked task before accepting delivery."))
    if instance.release_stage_id and instance.release_stage.state != "ACCEPTED":
        raise ValidationError(_("Accept the release before operational handover."))
    if instance.action.architecture_transitions.filter(realized_at__isnull=True).exists():
        raise ValidationError(_("Confirm the architecture transitions before operational handover."))
    instance.full_clean()
    instance.snapshot = arch.definition(instance)
    instance.accepted_at = timezone.now()
    instance.accepted_by = actor
    instance.save()
    from governance.services.grc_work import finish_task

    finish_task(instance)
    record_transition(instance, actor, "HANDOVER_ACCEPT", metadata={"digest": arch.digest(instance.snapshot)})
    return instance


def delivery_issues(demand):
    actions = m.PlanningAction.objects.filter(
        needs__inventory_item=demand, plan_revision__state="APPROVED"
    ).distinct()
    return [
        _("Accept the operational handover before evaluating the need result.")
        for action in actions
        if action.plan_revision.snapshot.get("restricted", {}).get("assurance")
        and not m.PlanningOperationalHandover.objects.filter(
            action=action, accepted_at__isnull=False
        ).exists()
    ]


@transaction.atomic
def configure_authority(actor, plan, body):
    arch.lock()
    # Graph before the plan row: a cycle edit holds the graph when it saves the plan (I1).
    lock_graph()
    plan = m.ICTPlan.objects.select_for_update().get(pk=plan.pk)
    planning_access.ensure_cycle_manager(actor, plan.cycle)
    if plan.revisions.filter(state__in=["APPRAISAL", "REVIEW"]).exists():
        raise ValidationError(_("Return the submitted revision before changing its decision authority."))
    if body is None:
        # Following the cycle again: its final-draft body, and later changes of it (R4-PLAN-01).
        body = plan.cycle.final_body
    elif not related(actor, m.GovernanceBody).filter(pk=body.pk).exists():
        raise PermissionDenied
    plan.approval_body = body
    from governance.services.planning import final_body_message, staffed_bodies

    # The cycle form refuses such a body; so does this page, before the submission finds it (R4-PLAN-01).
    if not staffed_bodies(plan.cycle, [body]):
        raise ValidationError(final_body_message(plan))
    # Another body than the cycle's final-draft body is a choice for this plan: it stops following the cycle.
    plan.approval_body_customized = body.pk != plan.cycle.final_body_id
    plan.save()
    record_transition(plan, actor, "PLANNING_AUTHORITY", metadata={"body": str(body.pk)})
    return plan


@transaction.atomic
def create_tactical_plan(actor, cycle, code, title, body, unit):
    arch.lock()
    lock_graph()
    cycle = m.PlanningCycle.objects.select_for_update().get(pk=cycle.pk)
    planning_access.ensure_cycle_manager(actor, cycle, action="create")
    if (
        cycle.mode != PlanningMode.SEPARATE
        or not related(actor, m.GovernanceBody).filter(pk=body.pk).exists()
    ):
        raise ValidationError(
            _("Additional tactical plans require a separate planning cycle and an accessible authority.")
        )
    plan = m.ICTPlan(
        cycle=cycle,
        kind="TACTICAL",
        unit=unit,
        code=code,
        title=title,
        approval_body=body,
        approval_body_customized=body.pk != cycle.final_body_id,
    )
    plan.full_clean()
    plan.save()
    record_transition(plan, actor, "TACTICAL_PLAN_CREATE")
    return plan


@transaction.atomic
def save_assessment(actor, instance, values):
    arch.lock()
    lock_graph()
    adding = instance._state.adding
    if not adding:
        instance = m.PlanningSolutionAssessment.objects.select_for_update().get(pk=instance.pk)
        if not visible_assessments(actor).filter(pk=instance.pk).exists():
            raise PermissionDenied
    if set(values) - set(arch.editable_fields(type(instance))):
        raise ValidationError(_("Unsupported or derived fields."))
    relations = apply_scoped_values(actor, instance, values, related)
    revision = (
        m.ICTPlanRevision.objects.select_for_update()
        .select_related("plan__cycle")
        .get(pk=instance.plan_revision_id)
    )
    team(actor, revision)
    editable(revision)

    if not instance.solution_id:
        raise ValidationError(_("Assess a planning solution with accepted needs."))
    planning_solutions.require(actor, instance.solution)
    planning_solutions.validate_links(
        instance.solution, instance.solution.needs.all(), instance.solution.goals.all()
    )
    if not instance.solution.needs.exists():
        raise ValidationError(_("Link accepted needs before assessing the solution."))
    # The solution owns new assessments. Retain demand only as legacy provenance:
    # assigning its first need would reserve that demand after a regrouping.
    instance.state = "DRAFT"
    instance.save()
    for name, rows in relations.items():
        getattr(instance, name).set(rows)
    record_transition(instance, actor, "SOLUTION_ASSESSMENT_SAVE")
    return instance


def assessment_definition(item):
    option = item.option
    # Never read or mutate the mutable global selection for an approved assessment.
    demand = item.solution or item.demand
    return arch.json_ready(
        {
            "requirements": item.requirements,
            **(
                {
                    "needs": [
                        {
                            "id": str(n.pk),
                            "inventory_id": str(n.inventory_item_id),
                            "description": n.description,
                            "outcome": n.expected_outcome,
                            "requirements": n.inventory_item.essential_requirements
                            if n.inventory_item_id
                            else "",
                        }
                        for n in item.solution.needs.select_related("inventory_item").order_by("pk")
                    ],
                    "analysis_level": item.solution.analysis_level,
                    "analysis_reason": item.solution.analysis_reason,
                    "single_option_reason": item.solution.single_option_reason,
                    "high_risk": item.solution.high_risk,
                    "significant_change": item.solution.significant_change,
                    "scope": item.solution.description,
                    "alternatives": list(
                        item.solution.options.order_by("pk").values(
                            "id",
                            "title",
                            "approach",
                            "description",
                            "expected_benefit",
                            "risks",
                            "initial_cost",
                            "annual_running_cost",
                            "migration_cost",
                            "retirement_cost",
                            "person_days",
                            "assumptions",
                        )
                    ),
                }
                if item.solution_id
                else {
                    "need": {
                        "id": str(demand.pk),
                        "description": demand.description,
                        "essential_requirements": demand.essential_requirements,
                        "beneficiaries": demand.beneficiaries,
                        "service": str(demand.service_id or ""),
                        "process": str(demand.process_id or ""),
                        "institutional_objective": str(demand.institutional_objective_id or ""),
                        "outcome": demand.expected_outcome,
                    }
                }
            ),
            "catalog_analysis": item.catalog_analysis,
            "conclusion": item.conclusion,
            "complementary_scope": item.complementary_scope,
            "dimensions": item.dimensions,
            "procurement_scope": item.procurement_scope,
            "comparison_years": item.comparison_years,
            "solution": {
                key: val
                for key, val in solution_snapshot(demand, option=option).items()
                if key not in {"reason", "decided_at"}
            },
            "lifecycle_cost": option.initial_cost
            + option.migration_cost
            + option.retirement_cost
            + option.annual_running_cost * item.comparison_years,
            "elements": [
                {"id": str(e.pk), "definition": arch.definition(e)} for e in item.elements.order_by("pk")
            ],
            "contracts": [
                {"id": str(c.pk), "updated_at": c.updated_at} for c in item.contracts.order_by("pk")
            ],
            "risks": [{"id": str(row.pk), "updated_at": row.updated_at} for row in item.risks.order_by("pk")],
            "controls": [
                {"id": str(row.pk), "updated_at": row.updated_at} for row in item.controls.order_by("pk")
            ],
            "continuity": [
                {"id": str(row.pk), "updated_at": row.updated_at}
                for row in item.continuity_plans.order_by("pk")
            ],
            "projects": sorted(str(pk) for pk in item.projects.values_list("pk", flat=True)),
            "scenario": scenario_definition(item.scenario) if item.scenario_id else None,
        }
    )


def scenario_definition(scenario):
    transitions = []
    for transition in (
        scenario.transitions.select_related("action")
        .prefetch_related("addressed_gaps")
        .order_by("element_id", "action__code", "kind")
    ):
        row = {
            "element": str(transition.element_id),
            "action": transition.action.code,
            "kind": transition.kind,
            "target": transition.target_definition,
            "attributes": transition.target_attributes,
        }
        gap_ids = sorted(str(gap.pk) for gap in transition.addressed_gaps.all())
        if gap_ids:
            # Preserve earlier evidence for empty sets and keep restricted identifiers out of plan artifacts.
            row["addressed_gaps_digest"] = arch.digest(gap_ids)
        transitions.append(row)
    return {
        "title": scenario.title,
        "baseline": scenario.baseline.digest,
        "target": scenario.target_description,
        "gaps": scenario.gaps,
        "transition_strategy": scenario.transition_strategy,
        "transitions": transitions,
    }


# The conclusion each alternative's approach fits; any other approach fits "GAP".
FITTING_CONCLUSIONS = {"REUSE": "EXISTING", "IMPROVE": "ADAPT"}


def conclusion_help(option=None):
    """The Conclusion field's help: the conclusion that fits ``option``'s approach, in the words of
    ``assessment_issues``, or every approach's while the alternative is unknown (R8-PLAN-04)."""
    conclusions = dict(m.PlanningSolutionAssessment._meta.get_field("conclusion").choices)
    if option:
        return _("For “%(current)s”, choose “%(fits)s”.") % {
            "current": option.get_approach_display(),
            "fits": conclusions[FITTING_CONCLUSIONS.get(option.approach, "GAP")],
        }
    approaches = dict(m.PlanningSolutionOption._meta.get_field("approach").choices)
    return _(
        "For “%(reuse)s”, choose “%(existing)s”; for “%(improve)s”, “%(adapt)s”; otherwise “%(gap)s”."
    ) % {
        "reuse": approaches["REUSE"],
        "existing": conclusions["EXISTING"],
        "improve": approaches["IMPROVE"],
        "adapt": conclusions["ADAPT"],
        "gap": conclusions["GAP"],
    }


def assessment_issues(item, *, current=False):
    issues = []
    simplified = bool(item.solution_id and item.solution.analysis_level == "SIMPLIFIED")
    modules = set() if simplified else {"architecture"}
    if item.scenario_id or item.elements.exists():
        modules.add("architecture")
    for field, module in {
        "contracts": "contracts-register",
        "risks": "risks",
        "controls": "compliance-programs",
        "continuity_plans": "continuity",
        "projects": "projects",
    }.items():
        if getattr(item, field).exists():
            modules.add(module)
    for module in modules:
        try:
            arch.require_module(module)
        except PermissionDenied:
            issues.append(_("A required module is disabled; the analysis cannot be waived."))

    if not item.requirements.strip() or not item.catalog_analysis.strip():
        issues.append(_("Describe the requirements and the alternatives examined."))
    solution = item.solution if item.solution_id else None
    if (
        solution
        and solution.analysis_level == "COMPLETE"
        and solution.options.count() < 2
        and not solution.single_option_reason.strip()
    ):
        # Asked before consolidating, where the choice would refuse it, and on the field: written later, it
        # would undo the consolidation (R13-PLAN-01).
        issues.append(
            Issue(
                _("Compare viable alternatives or explain why only one is viable."),
                url=reverse("management:planning-value-edit", args=["solutions", solution.pk])
                + "#id_single_option_reason",
            )
        )
    dimensions = (
        {key: DIMENSIONS[key] for key in ("capacity", "cost", "risk", "outcomes")}
        if simplified
        else DIMENSIONS
    )
    if not isinstance(item.dimensions, dict) or not set(dimensions).issubset(item.dimensions):
        issues.append(_("Assess every required technical dimension."))
    else:
        for key, label in dimensions.items():
            row = item.dimensions[key]
            if (
                not isinstance(row, dict)
                or type(row.get("applicable")) is not bool
                # A simplified analysis only details the dimensions that apply.
                or (not simplified or row["applicable"])
                and (not str(row.get("conclusion", "")).strip() or not str(row.get("evidence", "")).strip())
            ):
                issues.append(
                    _("Complete applicability, conclusion and evidence: %(dimension)s.")
                    % {"dimension": label}
                )
            if isinstance(row, dict) and row.get("pending"):
                issues.append(_("Resolve relevant pending evidence: %(dimension)s.") % {"dimension": label})
    if (
        not simplified
        and item.conclusion in {"EXISTING", "ADAPT"}
        and not item.elements.filter(kind="RESOURCE", resource__isnull=False).exists()
    ):
        issues.append(_("Identify the catalog elements supporting reuse or adaptation."))
    required = {conclusion: approach for approach, conclusion in FITTING_CONCLUSIONS.items()}.get(
        item.conclusion
    )
    if required and item.option.approach != required:
        # Name both ways out, with the labels the forms show (R7-PLAN-04).
        approaches = dict(item.option._meta.get_field("approach").choices)
        fits = FITTING_CONCLUSIONS.get(item.option.approach, "GAP")
        issues.append(
            Issue(
                _(
                    "With the conclusion “%(conclusion)s”, the alternative must be “%(approach)s”; "
                    "for “%(current)s”, choose “%(fits)s”."
                )
                % {
                    "conclusion": item.get_conclusion_display(),
                    "approach": approaches[required],
                    "current": item.option.get_approach_display(),
                    "fits": dict(item._meta.get_field("conclusion").choices)[fits],
                },
                url=reverse("management:planning-assessment-edit", args=[item.plan_revision_id, item.pk]),
            )
        )
    if (
        not simplified
        and item.option.approach != "NO_CHANGE"
        and item.conclusion != "EXISTING"
        and not item.scenario_id
    ):
        # Leads to the assessment form, which offers to create the scenario (R14-PLAN-01).
        issues.append(
            Issue(
                _("Describe the target architecture and transition for the proposed change."),
                url=reverse("management:planning-assessment-edit", args=[item.plan_revision_id, item.pk]),
            )
        )
    for element in item.elements.all():
        if not arch.is_current(element):
            issues.append(_("Verify or refresh the linked architecture evidence."))
    if item.scenario_id and not item.scenario.transition_strategy.strip():
        issues.append(_("Describe the implementation and retirement strategy before creating actions."))
    if current and (item.state != "COMPLETE" or item.snapshot != assessment_definition(item)):
        issues.append(unconsolidated())
    return issues


def unconsolidated():
    return _("Consolidate the current technical assessment before proceeding.")


@transaction.atomic
def complete_assessment(actor, item):
    arch.lock()
    lock_graph()
    item = (
        m.PlanningSolutionAssessment.objects.select_for_update()
        .select_related("plan_revision__plan__cycle")
        .get(pk=item.pk)
    )
    team(actor, item.plan_revision, consolidate=True)
    editable(item.plan_revision)
    issues = assessment_issues(item)
    if issues:
        raise ValidationError(issues)
    item.snapshot = assessment_definition(item)
    item.state = "COMPLETE"
    item.completed_by = actor
    item.completed_at = timezone.now()
    item.save()
    record_transition(
        item, actor, "SOLUTION_ASSESSMENT_CONSOLIDATE", metadata={"digest": arch.digest(item.snapshot)}
    )
    return item


def committed_budget_issues(revision):
    """A revision cannot cut, or drop, plan budget already committed by contracts or projected by
    procurements past supplier selection."""
    from governance.services.contracts import budget_item_lineages, committed_by_item, uncovered_committed

    def projected_by_item(items):
        # projected_amount(item) for each item, from the allocations of all their lineages at once.
        lineages = budget_item_lineages(items)
        allocated = dict(
            m.PlanningProcurementAllocation.objects.filter(
                budget_item_id__in=set().union(*lineages.values()),
                procurement__state__in=["SELECTION", "CONTRACTED"],
            )
            .values("budget_item_id")
            .annotate(total=Sum("amount"))
            .values_list("budget_item_id", "total")
        )
        return lineages, {
            pk: sum((allocated.get(line, Decimal(0)) for line in lineage), Decimal(0))
            for pk, lineage in lineages.items()
        }

    issues, covered = [], set()
    items = list(revision.planningbudgetitems.filter(action__isnull=False).select_related("action"))
    lineages, projections = projected_by_item(items)
    committed_amounts = committed_by_item(items)
    for item in items:
        covered |= lineages[item.pk]
        values = {"action": item.action.code, "year": item.fiscal_year}
        url = reverse("management:planning-content-edit", args=["budget", revision.pk, item.pk])
        committed = committed_amounts[item.pk]
        if committed > item.planned_amount:
            issues.append(
                Issue(
                    _(
                        "The budget of action %(action)s for %(year)s is below the %(amount)s already committed."
                    )
                    % {**values, "amount": format_money(committed)},
                    url=url,
                )
            )
        # Procurements reserve their projection; other commitments come on top of it.
        projected = projections[item.pk]
        reserved = projected + uncovered_committed(item) if projected else Decimal(0)
        if reserved > item.planned_amount:
            issues.append(
                Issue(
                    _(
                        "The budget of action %(action)s for %(year)s is below the %(amount)s projected by "
                        "procurements in supplier selection or contracted and committed outside them."
                    )
                    % {**values, "amount": format_money(reserved)},
                    url=url,
                )
            )
    used = list(
        m.PlanningBudgetItem.objects.filter(plan_revision__plan=revision.plan)
        .filter(
            Q(financial_entries__entry_type="COMMITMENT")
            | Q(procurement_allocations__procurement__state__in=["SELECTION", "CONTRACTED"])
        )
        .exclude(pk__in=covered)
        .select_related("action")
        .distinct()
    )
    _lineages, projections = projected_by_item(used)
    committed_amounts = committed_by_item(used)
    for item in used:
        if committed_amounts[item.pk] > 0 or projections[item.pk] > 0:
            issues.append(
                Issue(
                    _("Keep the budget of action %(action)s for %(year)s: contracts or procurements use it.")
                    % {"action": item.action.code if item.action_id else "—", "year": item.fiscal_year},
                    url=_plan_url(revision, "resources"),
                )
            )
    return issues


def _plan_url(revision, section):
    from governance.services.planning_workspace import cycle_url

    return cycle_url(revision.plan.cycle, "plan", revision=revision, section=section)


def plan_issues(revision):
    """Every pending item for submission, each an Issue linked to the page that fixes it."""
    from urllib.parse import urlencode

    from core.module_access import current_availability
    from governance.services.finance import appropriation_issues

    resources = _plan_url(revision, "resources")
    issues = planning_solutions.plan_issues(revision)
    if revision.planningbudgetitems.filter(planned_amount__lt=0).exists():
        issues.append(Issue(_("Annual planning allocations cannot be negative."), url=resources))
    issues += committed_budget_issues(revision)
    # Without the finance module the appropriation link can be neither seen nor changed.
    if current_availability().allows(("finance",)):
        issues += [Issue(issue, url=resources) for issue in appropriation_issues(revision)]
    if not revision.plan.cycle.appraisal_body_id:
        issues.append(
            Issue(
                _("Configure the committee responsible for appraising this plan."),
                url=reverse("management:planning-cycle-edit", args=[revision.plan.cycle_id])
                + "?"
                + urlencode({"next": _plan_url(revision, "approvals")}),
            )
        )
    if not revision.plan.approval_body_id:
        query = urlencode({"revision": revision.pk, "next": _plan_url(revision, "approvals")})
        issues.append(
            Issue(
                _("Configure the external authority approving this plan."),
                url=f"{reverse('management:planning-authority', args=[revision.plan_id])}?{query}",
            )
        )
    actions = list(revision.planningactions.select_related("strategic_action", "goal"))
    if revision.plan.kind == ICTPlanKind.STRATEGIC and not actions:
        issues.append(
            Issue(
                _("Define strategic macro actions and their annual budget limits."),
                url=_plan_url(revision, "actions"),
            )
        )
    for action in actions:
        issues += action_submission_issues(action)
    issues += [Issue(issue, url=resources) for issue in strategic_budget_issues(revision)]
    return list(dict.fromkeys(issues))


# Fields a draft may leave blank but the plan submission requires, so forms can say so up front:
# action_submission_issues checks the monitoring, preliminary analysis and handover texts,
# planning_solutions.action_issues the execution scope and planning._goal_issues the indicator targets.
SUBMISSION_FIELDS = {
    "action": ("solution", "goal", "execution_scope", "monitoring_method", "handover_requirements"),
    "strategic action": ("solution", "goal", "execution_scope", "monitoring_method", "preliminary_analysis"),
    "goal": ("indicator_commitments",),
}


def action_submission_issues(action):
    """What submitting the plan requires of one action, each linked to where it is fixed."""
    from urllib.parse import urlencode

    revision = action.plan_revision
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    issues = []
    if not action.monitoring_method.strip():
        issues.append(
            Issue(
                _("Define monitoring and evaluation for action %(action)s.") % {"action": action.code},
                url=edit,
            )
        )
    if revision.plan.kind == ICTPlanKind.STRATEGIC:
        if not action.preliminary_analysis.strip():
            issues.append(
                Issue(
                    _("Record the preliminary reuse analysis for action %(action)s.")
                    % {"action": action.code},
                    url=edit,
                )
            )
        if not action.budget_items.exists():
            # The block is "Budget", not the limits one; its form opens with the action chosen (R4-PLAN-02).
            add_budget = reverse("management:planning-content-create", args=["budget", revision.pk])
            issues.append(
                Issue(
                    _("Add at least one budget item per year (zero allowed) for strategic action %(action)s.")
                    % {"action": action.code},
                    url=f"{add_budget}?{urlencode({'action': action.pk})}",
                )
            )
        return issues
    if revision.plan.kind == ICTPlanKind.TACTICAL and (
        not action.strategic_action_id
        or action.strategic_action.plan_revision_id != revision.strategic_plan_revision_id
    ):
        issues.append(
            Issue(
                _("Link action %(action)s to its authorizing strategic action.") % {"action": action.code},
                url=edit,
            )
        )
    if not action.handover_requirements.strip():
        issues.append(
            Issue(
                _("Define operational handover requirements for action %(action)s.")
                % {"action": action.code},
                url=edit,
            )
        )
    return issues


def strategic_budget_issues(revision):
    if revision.plan.kind != ICTPlanKind.TACTICAL:
        return []
    issues = []
    strategic = revision.strategic_plan_revision
    if not strategic or strategic.state != "APPROVED":
        return [_("An approved strategic plan must authorize the tactical commitments.")]
    # A tactical plan kept in force may still name an earlier version of the macro-action: it draws on the
    # same authorization.
    lineage = m.revision_lineage_map(strategic)
    others = m.PlanningBudgetItem.objects.filter(
        plan_revision__state="APPROVED",
        plan_revision__plan__current_revision_id=F("plan_revision_id"),
        action__strategic_action__in=list(lineage),
    ).exclude(plan_revision__plan_id=revision.plan_id)
    totals = {}
    for entry in list(others.select_related("action")) + list(
        revision.planningbudgetitems.select_related("action")
    ):
        if entry.planned_amount < 0:
            issues.append(_("Annual planning allocations cannot be negative."))
            continue
        if not entry.action_id or not entry.action.strategic_action_id:
            issues.append(_("Every tactical budget item must refer to an authorized strategic action."))
            continue
        key = (
            lineage.get(entry.action.strategic_action_id, entry.action.strategic_action_id),
            entry.fiscal_year,
        )
        totals[key] = totals.get(key, Decimal(0)) + entry.planned_amount
    for (action_id, year), allocated in totals.items():
        limit = strategic.planningbudgetitems.filter(action_id=action_id, fiscal_year=year).aggregate(
            total=Sum("planned_amount")
        )["total"] or Decimal(0)
        if allocated > limit:
            issues.append(
                _("Tactical allocations exceed the strategic authorization for %(year)s.") % {"year": year}
            )
    return issues


def payload(revision, *, public=False, restricted=True):
    if public or not restricted:
        return {"assessments_omitted": True}
    return {
        "assessments": [
            {
                "solution": str(a.solution_id or ""),
                "needs": list(a.solution.needs.values_list("code", flat=True)) if a.solution_id else [],
                "need": str(a.demand_id or ""),
                "state": a.state,
                "evidence": a.snapshot,
            }
            for a in revision.solution_assessments.order_by("demand_id", "solution_id", "pk")
        ],
        "scenarios": [scenario_definition(s) for s in revision.architecture_scenarios.order_by("title")],
        "action_requirements": [
            {
                "code": a.code,
                "strategic_action": a.strategic_action.code if a.strategic_action_id else None,
                "preliminary_analysis": a.preliminary_analysis,
                "monitoring": a.monitoring_method,
                "handover": a.handover_requirements,
            }
            for a in revision.planningactions.select_related("strategic_action").order_by("code")
        ],
        "committee": authority_snapshot(revision.plan.cycle.appraisal_body),
        "approving_authority": authority_snapshot(revision.plan.approval_body),
    }


def authority_snapshot(body):
    return {"id": str(body.pk), "name": body.name, "mandate": body.mandate} if body else None


def _action_in_force(action):
    """``action`` or its later revision in the approved plan revision in force."""
    if action.plan_revision.state == "APPROVED":
        return action
    return (
        m.PlanningAction.objects.filter(
            pk__in=m.successor_action_ids({action.pk}), plan_revision__state="APPROVED"
        )
        .select_related("plan_revision__plan")
        .first()
        or action
    )


def approved_procurement_scope(assessment):
    """The acquisition scope the technical assessment authorized."""
    if assessment.conclusion in {"EXISTING", "ADAPT"}:
        return assessment.complementary_scope
    return assessment.procurement_scope


def procurement_issues(procurement, state=None):
    """Pending items of the procurement; ``state`` is the one it leaves when checked on a transition."""
    from governance.services.contracts import uncovered_committed

    state = state or procurement.state

    issues = []
    allocations = list(
        procurement.allocations.select_related(
            "assessment__plan_revision__plan", "action__plan_revision__plan"
        )
    )
    if not allocations:
        return [_("Link the procurement to an approved assessment and annual allocation.")]
    for row in allocations:
        assessment, revision = row.assessment, row.action.plan_revision
        # Authorized by an earlier revision, the action must still be in the revision in force.
        in_force = _action_in_force(row.action).plan_revision
        if (
            in_force.plan.kind == ICTPlanKind.STRATEGIC
            or in_force.state != "APPROVED"
            or in_force.plan.current_revision_id != in_force.pk
            or not in_force.start_date <= timezone.localdate() <= in_force.end_date
        ):
            issues.append(
                _("A current approved tactical or consolidated plan must authorize the acquisition.")
            )
        if not revision.decisions.filter(
            gate="COMMITTEE_APPRAISAL", outcome="APPROVED", snapshot_hash=revision.content_hash
        ).exists():
            issues.append(_("Committee appraisal of this authorization could not be proven."))
        if not revision.decisions.filter(
            gate="FINAL_DRAFT", outcome="APPROVED", snapshot_hash=revision.content_hash
        ).exists():
            issues.append(_("Final approval of this authorization could not be proven."))
        if assessment.solution_id and (
            assessment.solution.state != "SELECTED"
            or assessment.solution.selected_option_id != assessment.option_id
        ):
            issues.append(_("The chosen alternative needs its own consolidated assessment."))
        issues.extend(assessment_issues(assessment, current=True))
        if assessment.conclusion in {"EXISTING", "ADAPT"}:
            if not assessment.complementary_scope.strip():
                issues.append(_("The catalog already meets the need; duplicate procurement is blocked."))
            elif row.scope.strip() != assessment.complementary_scope.strip():
                issues.append(_("Limit the acquisition to the approved complementary scope."))
        if assessment.option.approach == "NO_CHANGE":
            issues.append(_("The approved solution does not authorize procurement."))
        approved_scope = approved_procurement_scope(assessment)
        if not approved_scope.strip() or row.scope.strip() != approved_scope.strip():
            issues.append(
                _("The acquisition must match the scope explicitly approved in the technical assessment.")
            )
        covered_demands = (
            set(assessment.solution.needs.values_list("inventory_item_id", flat=True))
            if assessment.solution_id
            else {assessment.demand_id}
        )
        if not row.action.needs.filter(inventory_item_id__in=covered_demands).exists() or (
            assessment.solution_id and row.action.solution_id != assessment.solution_id
        ):
            issues.append(_("The action does not cover this procurement need."))
        if not row.scope.strip() or row.amount <= 0:
            issues.append(_("Specify the authorized scope and positive annual amount."))
        # The pipeline spreads an allocation within its own year from the expected start: none would show.
        # Allocations are fixed from supplier selection on, so only earlier states are asked to fix it.
        if (
            state in {"PLANNED", "PREPARATION"}
            and procurement.expected_start
            and row.fiscal_year < procurement.expected_start.year
        ):
            issues.append(
                _(
                    "The allocation of action %(action)s for %(year)s falls before the expected contract start."
                )
                % {"action": row.action.code, "year": row.fiscal_year}
            )
        if not row.budget_item_id:
            # Allocations recorded per action and year before budget items; procurements already
            # in supplier selection keep them as authorized.
            if state in {"PLANNED", "PREPARATION"}:
                issues.append(
                    _("Distribute the allocation of action %(action)s for %(year)s among its budget items.")
                    % {"action": row.action.code, "year": row.fiscal_year}
                )
            continue
        # Every procurement past supplier selection, and this one, share each budget item's amount.
        item = m.current_budget_item(row.budget_item)
        sharing = m.PlanningProcurementAllocation.objects.filter(
            budget_item__in=m.budget_item_lineage(item)
        ).filter(Q(procurement__state__in=["SELECTION", "CONTRACTED"]) | Q(procurement=procurement))
        # Commitments outside these projections (other contracts, direct expenses) use the item too.
        used = (sharing.aggregate(total=Sum("amount"))["total"] or Decimal(0)) + uncovered_committed(
            item, procurements=sharing.values("procurement_id")
        )
        if used > item.planned_amount:
            issues.append(
                _("Procurement allocations exceed the %(category)s budget of action %(action)s for %(year)s.")
                % {"category": item.category, "action": row.action.code, "year": item.fiscal_year}
            )
    covered = set()
    for row in allocations:
        covered.update(
            row.action.needs.filter(pk__in=row.assessment.solution.needs.values("pk")).values_list(
                "inventory_item_id", flat=True
            )
            if row.assessment.solution_id
            else [row.assessment.demand_id]
        )
    if procurement.demand_ids() - covered:
        issues.append(_("Every participating need requires an authorized allocation."))
    return list(dict.fromkeys(issues))


def require_procurement(procurement, state=None):
    arch.require_module("planning-cycles")
    arch.require_module()
    issues = procurement_issues(procurement, state)
    if issues:
        raise ValidationError(issues)


@transaction.atomic
def save_allocation(actor, instance, values):
    arch.lock()
    lock_graph()
    adding = instance._state.adding
    if not adding:
        instance = m.PlanningProcurementAllocation.objects.select_for_update().get(pk=instance.pk)

        require(actor, instance.procurement, "update")
        if instance.procurement.state not in {"PLANNED", "PREPARATION"}:
            raise ValidationError(_("Preserve the authorized allocation after supplier selection."))
    if set(values) - set(arch.editable_fields(type(instance))):
        raise ValidationError(_("Unsupported fields."))
    for name, value in values.items():
        if not adding and name == "procurement" and getattr(value, "pk", None) != instance.procurement_id:
            raise ValidationError(_("The parent procurement is immutable."))
    apply_scoped_values(actor, instance, values, related)
    # The procurement the caller loaded may predate a selection committed while this waited for the lock.
    instance.procurement = m.PlanningProcurement.objects.select_for_update().get(pk=instance.procurement_id)

    require(actor, instance.procurement, "update")
    if instance.procurement.state not in {"PLANNED", "PREPARATION"}:
        raise ValidationError(_("Preserve the authorized allocation after supplier selection."))
    instance.save()
    record_transition(instance, actor, "PROCUREMENT_ALLOCATION_SAVE")
    return instance


@transaction.atomic
def delete_allocation(actor, instance):
    """A wrong allocation goes away while the procurement still prepares; after selection it is preserved."""
    arch.lock()
    lock_graph()
    procurement_id = m.PlanningProcurementAllocation.objects.values_list("procurement_id", flat=True).get(
        pk=instance.pk
    )
    procurement = m.PlanningProcurement.objects.select_for_update().get(pk=procurement_id)
    instance = m.PlanningProcurementAllocation.objects.select_for_update().get(pk=instance.pk)
    instance.procurement = procurement

    require(actor, instance.procurement, "update")
    if instance.procurement.state not in {"PLANNED", "PREPARATION"}:
        raise ValidationError(_("Preserve the authorized allocation after supplier selection."))
    instance.delete()


def can_triage(actor, demand):
    # Contributors hold planning "update" too: routing the demand (the triage task) takes "execute".
    return has_action_capability(
        actor, CapabilityCode.PLANNING_MANAGE, "execute", unit_id=str(demand.unit_id)
    )


@transaction.atomic
def triage(actor, demand, disposition, reason, *, service=None, project=None):
    arch.lock()
    lock_graph()

    demand = m.PlanningDemand.objects.select_for_update().get(pk=demand.pk)
    require(actor, demand)
    if not can_triage(actor, demand):
        raise PermissionDenied(_("Only the unit's planning managers triage demands."))
    if (
        disposition not in {"OPERATION", "IMPROVEMENT", "EXISTING", "PLANNING", "DEFERRED"}
        or not reason.strip()
    ):
        raise ValidationError(_("Select a disposition and explain the triage decision."))
    if demand.state in {"SATISFIED", "WITHDRAWN"}:
        raise ValidationError(_("Reopen the need before triage."))
    process = demand.process if disposition == "IMPROVEMENT" and service is None else None
    if disposition in {"OPERATION", "IMPROVEMENT"} and service is None and process is None:
        raise ValidationError(_("Select the existing service responsible for this need."))
    if disposition == "EXISTING" and project is None:
        raise ValidationError(_("Identify the existing initiative."))
    for record in (service, project, process):
        if record and not value_related(actor, type(record)).filter(pk=record.pk).exists():
            raise PermissionDenied
    # A referral's task stays with the service owner whatever the new disposition.
    if demand.triage_task_id and (
        demand.triage != disposition or demand.triage_service_id != (service.pk if service else None)
    ):
        raise ValidationError(
            _("Preserve the existing referral; record another need for a different destination.")
        )
    if disposition in {"OPERATION", "IMPROVEMENT"}:
        from datetime import timedelta

        from governance.services import service_management
        from work.services import create_task

        responsible = service or process
        if responsible.unit_id != demand.unit_id:
            raise ValidationError(_("Select a service in the unit responsible for the need."))
        if disposition == "IMPROVEMENT" and not demand.triage_improvement_id:
            arch.require_module("service-management")
            improvement = m.ServiceImprovement(
                unit=demand.unit,
                owner=responsible.owner,
                title=demand.title,
                service=service,
                process=process,
                source_key=f"planning-demand:{demand.pk}",
                expected_result=demand.expected_outcome,
                due_date=timezone.localdate() + timedelta(days=30),
            )
            service_management.require(actor, improvement, "create")
            improvement.save()
            demand.triage_improvement = improvement
            record_transition(
                improvement,
                actor,
                "PLANNING_NEED_REFERRAL",
                metadata={"need": str(demand.pk), "reason": reason},
            )
        if not demand.triage_task_id:
            demand.triage_task = create_task(
                actor=actor,
                title=demand.title,
                assignee=responsible.owner,
                unit=demand.unit,
                description=f"{demand.description}\n\n{demand.expected_outcome}\n\n{reason}",
                acceptance_criteria=demand.essential_requirements,
            )
            if demand.triage_improvement_id:
                demand.triage_improvement.task = demand.triage_task
                demand.triage_improvement.save()
    demand.triage = disposition
    demand.triage_reason = reason
    demand.triage_service = service
    demand.triage_project = project
    demand.save()
    settle_requests(request_subject(demand))
    record_transition(demand, actor, "NEED_TRIAGE", metadata={"disposition": disposition, "reason": reason})
    notify(
        demand.requester,
        key=f"planning-demand-triage:{demand.pk}:{demand.updated_at.isoformat()}",
        title=format_lazy(gettext_lazy("Demand triaged: {value0}"), value0=demand.title),
        message=format_lazy("{}: {}", localized_choice_label(demand, "triage"), reason),
        link=reverse("management:planning-value-detail", args=["needs", demand.pk]),
        actor=actor,
    )
    return demand
