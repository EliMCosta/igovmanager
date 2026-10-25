from decimal import Decimal

import pytest
from django.utils import translation

from governance import models as m
from governance.services import planning
from governance.services import planning_assurance as assurance
from governance.services import planning_value as value
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _decision
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


@pytest.fixture(autouse=True)
def english_messages():
    with translation.override("en"):
        yield


def demand(actor, unit, **overrides):
    return value.save_record(
        actor,
        m.PlanningDemand(),
        {
            "unit": unit,
            "owner": actor,
            "title": "Reduce citizen waiting time",
            "category": "SERVICE",
            "description": "Slow service",
            "justification": "Citizen access",
            "expected_outcome": "Reduce turnaround to five days",
            "visibility": "INTERNAL",
            **overrides,
        },
    )


def option(actor, need, **overrides):
    solution = (
        overrides.pop("solution", None)
        or m.PlanningSolution.objects.filter(needs__inventory_item=need).order_by("-created_at").first()
    )
    return value.save_record(
        actor,
        m.PlanningSolutionOption(),
        {
            "solution": solution,
            "title": "Reuse the existing service",
            "approach": "REUSE",
            "description": "Simplify the workflow",
            "expected_benefit": "Faster access",
            "risks": "Adoption",
            "initial_cost": Decimal("100.00"),
            "annual_running_cost": Decimal("10.00"),
            "person_days": Decimal("2"),
            "assumptions": "Two staff days based on a pilot",
            **overrides,
        },
    )


def prepared(case):
    manager, approver, cycle, foundation, need, revision, action = case
    # Inventory approval updates another cycle instance. Keep its approved basis
    # when this helper adjusts the deliberating body (also outside the SQLite world).
    cycle.refresh_from_db()
    cycle.appraisal_body = cycle.final_body
    cycle.save(update_fields=["appraisal_body", "updated_at"])
    assurance.configure_authority(manager, revision.plan, cycle.final_body)
    action.monitoring_method = "Owner reviews approved indicator monthly; evaluate after 90 days."
    action.handover_requirements = "Service owner accepts support, knowledge, monitoring and recovery."
    action.estimated_person_days = 2
    action.save()
    m.PlanningResourceEnvelope.objects.get_or_create(
        plan_revision=revision,
        unit=need.unit,
        fiscal_year=revision.start_date.year,
        defaults={
            "available_budget": 100000,
            "available_person_days": 100,
            "operating_person_days": 20,
            "assumptions": "Confirmed annual team capacity and funding",
        },
    )
    need.refresh_from_db()
    chosen = option(manager, need.inventory_item, approach="NO_CHANGE")
    assessment = assurance.save_assessment(
        manager,
        revision.solution_assessments.get(solution=chosen.solution),
        {
            "plan_revision": revision,
            "solution": chosen.solution,
            "option": chosen,
            "requirements": "Existing turnaround and essential availability remain adequate.",
            "catalog_analysis": "Reuse and all transformation alternatives evaluated with the service owner.",
            "conclusion": "GAP",
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": "Evaluated",
                    "evidence": "Owner evidence and baseline",
                }
                for key in assurance.DIMENSIONS
            },
        },
    )
    assurance.complete_assessment(manager, assessment)
    value.select_option(
        manager, need.inventory_item, chosen, "All alternatives considered; retain for this cycle."
    )

    revision.refresh_from_db()
    return revision, assessment


def investment(case, *, approach="BUY", conclusion="GAP", complementary="", approve=True):
    from core.models import Role, RoleAssignment
    from governance.services import architecture as arch
    from tests.support.architecture import element

    manager, approver, _, _, need, _, action = case
    RoleAssignment.objects.get_or_create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=need.unit)
    revision, assessment = prepared(case)
    existing = arch.verify(manager, element(manager, need.unit), "Process verified")
    if conclusion in {"EXISTING", "ADAPT"}:
        service = m.Service.objects.create(
            service_type="BUSINESS",
            name="Reusable service",
            slug="reusable",
            unit=need.unit,
            owner=manager,
            description="Existing capacity",
        )
        existing = element(
            manager,
            need.unit,
            "RESOURCE",
            kind="RESOURCE",
            resource=m.TopologyNode.objects.get(service=service),
        )
    existing = arch.verify(manager, existing, "Verified current capacity")
    baseline = arch.capture(manager, need.unit, "Decision baseline")
    scenario = arch.save_record(
        manager,
        m.ArchitectureScenario(),
        {
            "unit": need.unit,
            "owner": manager,
            "title": "Transition scenario",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Better case handling",
            "gaps": "Turnaround",
            "transition_strategy": "Pilot, accept, then operate",
        },
    )
    transition = arch.save_record(
        manager,
        m.ArchitectureTransition(),
        {
            "unit": need.unit,
            "owner": manager,
            "title": "Process transition",
            "scenario": scenario,
            "element": existing,
            "action": action,
            "kind": "CHANGE",
            "target_definition": "Approved process improvement",
            "target_attributes": {"description": "Approved future process"},
        },
    )
    chosen = option(
        manager,
        need.inventory_item,
        approach=approach,
        **(
            {
                "partner": "Partner agency",
                "partnership_reference": "Agreement 1",
                "partnership_commitments": "Shared delivery",
            }
            if approach == "PARTNER"
            else {}
        ),
    )
    from governance.services import planning_solutions

    solution = assessment.solution
    solution.analysis_level = "COMPLETE"
    solution.single_option_reason = "Other alternatives evaluated in the assessment"
    solution.save()
    assessment = assurance.save_assessment(
        manager,
        assessment,
        {
            "option": chosen,
            "scenario": scenario,
            "elements": [existing],
            "conclusion": conclusion,
            "procurement_scope": "Approved implementation",
            "complementary_scope": complementary,
        },
    )
    assurance.complete_assessment(manager, assessment)
    planning_solutions.select_option(manager, solution, chosen, "Investment alternatives evaluated")
    if approve:
        planning.submit_plan_revision(revision, manager, approver)
        _approve_plan(revision, approver, **_decision("INVESTMENT"))
    revision.refresh_from_db()
    assessment.refresh_from_db()
    return revision, assessment, transition, existing, baseline


def procurement(case, assessment, *, amount=60000, scope="Approved implementation", budget_item=None):
    actor, _, _, _, need, _, action = case
    record = value.save_record(
        actor,
        m.PlanningProcurement(),
        {
            "demand": need.inventory_item,
            "title": "Authorized procurement",
            "fiscal_year": action.planned_start.year,
            "pca_reference": f"PCA-{m.PlanningProcurement.objects.count() + 1}",
            "dfd_url": "https://example.org/dfd",
            "external_url": "https://example.org/procurement",
            "etp_url": "https://example.org/etp",
            "tr_url": "https://example.org/tr",
        },
    )
    assurance.save_allocation(
        actor,
        m.PlanningProcurementAllocation(),
        {
            "procurement": record,
            "assessment": assessment,
            "budget_item": budget_item or action.budget_items.get(fiscal_year=record.fiscal_year),
            "amount": amount,
            "scope": scope,
        },
    )
    lot(actor, record)
    return record


def lot(actor, record, number=1):
    return value.save_record(
        actor, m.ProcurementLot(), {"procurement": record, "number": number, "title": f"Lot {number}"}
    )
