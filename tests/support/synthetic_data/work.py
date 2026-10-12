"""Synthetic projects, tasks, Scrum delivery, flows and pools."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from core.models import AccessRole, AssignmentSource, Capability, Role, RoleAssignment
from governance.models import PlanningAction
from governance.services.planning_solutions import execution_scope_snapshot
from tests.support.synthetic_data._shared import SEED_OPERATOR_USERNAME, SyntheticContext, _text_upload
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.flows import save_template
from work.models import PlanningActionProjectLink
from work.project_services import create_baseline, save_dependency, save_resource
from work.scheduling import SchedulePreviewRequired
from work.scrum_services import save_scrum, scrum_action
from work.services import (
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    configure_pool_policy,
    create_project,
    create_task,
    follow_task,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_task,
)


def _save_reviewed_dependency(**kwargs):
    try:
        return save_dependency(**kwargs)
    except SchedulePreviewRequired as exc:
        return save_dependency(**kwargs, preview_token=exc.preview["token"])


def _seed_work(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    work_role, _ = AccessRole.objects.update_or_create(
        code="ACCEPTANCE_WORK_MANAGER",
        defaults={
            "name": "Acceptance environment execution manager",
            "description": "Allow operation of assigned synthetic projects and tasks.",
            "active": True,
            "protected": False,
        },
    )
    work_role.capabilities.set(
        Capability.objects.filter(code__startswith="portfolio.projects.")
        | Capability.objects.filter(code__startswith="management.tasks.")
    )
    for user in (bruno, diego, katia):
        RoleAssignment.objects.update_or_create(
            user=user,
            role=work_role,
            unit=None,
            defaults={"source": AssignmentSource.LOCAL},
        )
    action = PlanningAction.objects.get(code="ACE-ACAO-01")
    project = create_project(
        actor=admin,
        code="ACE-PRJ-01",
        products=[context.product],
        title="Service Portal Redundancy",
        description="Execute action ACE-ACAO-01: portal redundancy, recovery, and validation.",
        manager=bruno,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=action,
        project=project,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, project),
    )
    for user in (diego, katia):
        add_project_member(actor=admin, project=project, user=user, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    project_delivery = update_task(
        actor=admin,
        task=project.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Redundant portal environment",
        acceptance_criteria="Infrastructure accepted, recovery validated, and transition completed.",
    )
    infrastructure = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Redundant infrastructure deployment",
        position=1,
        description="Portal environment inventory, connectivity, and replication.",
        acceptance_criteria="Second node available, replication validated, and inventory updated.",
    )
    validation = create_task(
        actor=admin,
        project=project,
        assignee=katia,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Acceptance testing and operational transition",
        position=2,
        description="Recovery exercise, user department acceptance, and handover to support.",
        acceptance_criteria="ACE-PCN-01 RTO/RPO demonstrated and operations briefed on rollback.",
    )
    recovery = create_task(
        actor=admin,
        project=project,
        assignee=diego,
        parent=project_delivery,
        structure_type="PACKAGE",
        title="Recovery validation",
        position=1,
        description="Prepare the window and demonstrate service recovery.",
        acceptance_criteria="Exercise minutes with measured times and user department validation.",
    )
    tasks = []
    scenarios = (
        (
            "Validate the portal dependency inventory",
            diego,
            0,
            "done",
            "Inventory checked against catalog topology.",
        ),
        (
            "Configure cluster replication",
            diego,
            14,
            "start",
            "Configuration under acceptance testing; failover validation pending.",
        ),
        (
            "Enable second-node connectivity",
            katia,
            -3,
            "block",
            "Awaiting firewall authorization from the cloud supplier.",
        ),
        (
            "Validate the recovery window with user departments",
            katia,
            7,
            "wait",
            "Awaiting window confirmation from user departments.",
        ),
        (
            "Repeat the portal recovery exercise",
            diego,
            30,
            "",
            "Repeat the exercise after correcting supplier escalation; target ACE-PCN-01 RTO/RPO.",
        ),
        (
            "Purchase dedicated portal equipment",
            bruno,
            20,
            "cancel",
            "Procurement replaced by existing contracted cloud infrastructure.",
        ),
    )
    for position, (title, assignee, offset, transition, note) in enumerate(scenarios, start=1):
        task = create_task(
            actor=admin,
            project=project,
            title=title,
            description=note,
            parent=recovery if position in {4, 5} else infrastructure,
            position=position,
            acceptance_criteria="Technical validation recorded in the checklist and evidence attached to the task.",
            assignee=assignee,
            start_date=context.today - timedelta(days=14),
            due_date=context.today + timedelta(days=offset),
            priority="HIGH" if offset < 0 else "NORMAL",
        )
        tasks.append(task)
        follow_task(actor=bruno, task=task)
        item = add_checklist_item(actor=assignee, task=task, title="Record technical validation")
        if transition == "done":
            toggle_checklist_item(actor=assignee, item=item)
            comment = add_comment(actor=assignee, task=task, body=note)
            add_attachment(
                actor=assignee,
                task=task,
                comment=comment,
                upload=_text_upload(
                    "inventario-dependencias.txt",
                    "Service Portal → Protocol → Integration Bus → Application Cluster.\nAlso validate the relationships recorded in the catalog topology.\n",
                ),
            )
        if transition in {"done", "wait", "block"}:
            task = transition_task(actor=assignee, task=task, action="start")
        if transition:
            task = transition_task(actor=assignee, task=task, action=transition, justification=note)
        if transition != "done":
            add_comment(actor=assignee, task=task, body=note)
    create_task(
        actor=admin,
        project=project,
        parent=validation,
        position=2,
        acceptance_criteria="Procedure reviewed by an architect and linked to change CHG-ACE-001.",
        title="Review the cluster rollback procedure",
        description="Architect review before the CHG-ACE-001 change window.",
        required_role=AccessRole.objects.get(pk="SERVICE_ARCHITECT"),
        start_date=context.today,
        due_date=context.today + timedelta(days=5),
    )
    handover = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=project_delivery,
        title="Prepare assisted transition",
        position=4,
        acceptance_criteria="Support team ready to receive the environment.",
    )
    handover_task = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=handover,
        title="Review guidance with support",
        position=1,
        start_date=context.today,
        due_date=context.today + timedelta(days=10),
        acceptance_criteria="Guidance reviewed and questions recorded.",
    )
    add_checklist_item(actor=bruno, task=handover_task, title="Confirm access to the operational procedure")
    portal_acceptance = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=validation,
        title="Portal redundancy acceptance",
        structure_type="MILESTONE",
        position=3,
        start_date=context.today + timedelta(days=35),
        due_date=context.today + timedelta(days=35),
        description="Operational go-live decision after the recovery exercise.",
        acceptance_criteria="User departments and ICT approve minutes containing RTO/RPO results.",
    )
    _save_reviewed_dependency(actor=admin, predecessor=tasks[1], successor=tasks[4], lag=1)
    _save_reviewed_dependency(actor=admin, predecessor=tasks[2], successor=tasks[4])
    _save_reviewed_dependency(actor=admin, predecessor=tasks[4], successor=portal_acceptance)
    _seed_project_records(
        context,
        project,
        delivery=infrastructure,
        estimated="80000.00",
        actual="32000.00",
        scope="Deploy a second node, replication, and connectivity, and validate portal recovery.",
        risk_title="Supplier connectivity authorization delay",
        risk_response="Escalate authorization through the contract inspector and test the route before acceptance.",
    )
    training = create_project(
        actor=admin,
        code="ACE-PRJ-02",
        products=[context.product],
        title="Service recovery training",
        description="Prepare training under ACE-PESSOAL-01 for redundant environment operations.",
        manager=bruno,
        unit=context.units["TIC"],
        planned_start=context.today + timedelta(days=15),
        planned_end=context.today + timedelta(days=60),
        institutional_objective=context.institutional_objective_version.objective,
    )

    PlanningActionProjectLink.objects.create(
        action=action,
        project=training,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, training),
    )
    training_delivery = update_task(
        actor=admin,
        task=training.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Team trained in service recovery",
        acceptance_criteria="Workshop completed and operator independence assessed.",
    )
    preparation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=1,
        parent=training_delivery,
        title="Training preparation",
        description="Organize the instructor, lab, materials, and participants.",
        acceptance_criteria="Lab tested and materials approved by operations.",
    )
    execution = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=2,
        parent=training_delivery,
        title="Training execution and assessment",
        description="Run a practical workshop and assess operator independence.",
        acceptance_criteria="Participants execute the recovery procedure and record the assessment.",
    )
    organization = create_task(
        actor=admin,
        project=training,
        parent=preparation,
        position=1,
        acceptance_criteria="Instructor confirmed, participants invited, and lab reserved.",
        assignee=bruno,
        title="Organize service recovery training",
        description="Define the instructor, participants, and lab for action ACE-PESSOAL-01.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=7),
    )

    material = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=2,
        title="Prepare the lab and recovery procedure",
        description="Reproduce the redundant environment in the lab and review exercise procedures.",
        acceptance_criteria="Procedure executed fully in the lab without production access.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=12),
    )
    ready = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=3,
        title="Training readiness approved",
        structure_type="MILESTONE",
        start_date=training.planned_start + timedelta(days=15),
        due_date=training.planned_start + timedelta(days=15),
        description="Verify infrastructure, content, and participant availability.",
        acceptance_criteria="Manager approves materials, lab, and participant list.",
    )
    workshop = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=1,
        title="Run the service recovery workshop",
        description="Simulate primary node failure, failover, and restoration in the lab.",
        acceptance_criteria="Attendance recorded and each participant completes the practical exercise.",
        start_date=training.planned_start + timedelta(days=18),
        due_date=training.planned_start + timedelta(days=22),
    )
    evaluation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=2,
        title="Consolidate operator assessments",
        description="Consolidate exercise results and identify further training needs.",
        acceptance_criteria="At least 80% of participants recover the service without assistance.",
        start_date=training.planned_start + timedelta(days=25),
        due_date=training.planned_start + timedelta(days=30),
    )
    finished = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=3,
        title="Team qualified for recovery",
        structure_type="MILESTONE",
        description="Training accepted by the manager and operations team.",
        acceptance_criteria="Assessment report approved and materials provided to support.",
        start_date=training.planned_end,
        due_date=training.planned_end,
    )
    _save_reviewed_dependency(actor=admin, predecessor=organization, successor=material, dependency_type="SS")
    for predecessor, successor in (
        (organization, ready),
        (material, ready),
        (ready, workshop),
        (workshop, evaluation),
        (evaluation, finished),
    ):
        _save_reviewed_dependency(actor=admin, predecessor=predecessor, successor=successor)
    _seed_project_records(
        context,
        training,
        delivery=preparation,
        estimated="12000.00",
        actual="0.00",
        scope="Prepare the lab, train operators, and assess service recovery in a practical workshop.",
        risk_title="Operator unavailability during the workshop",
        risk_response="Reserve schedules early and split participants into groups with operational coverage.",
    )

    _seed_scrum_software(context)


def _seed_scrum_software(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    project = create_project(
        actor=admin,
        code="ACE-PRJ-03",
        title="Service Portal Development",
        description="Develop portal software incrementally: authentication, requests, notifications, and digital service tracking.",
        manager=bruno,
        manager_role="SCRUM_MASTER",
        products=[context.product],
        approach="SCRUM",
        scrum_enabled=True,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=context.today - timedelta(days=28),
        planned_end=context.today + timedelta(days=90),
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=PlanningAction.objects.get(code="ACE-ACAO-01"),
        scope_snapshot=execution_scope_snapshot(PlanningAction.objects.get(code="ACE-ACAO-01"), project),
        project=project,
        created_by=admin,
    )
    add_project_member(actor=admin, project=project, user=diego, unit=context.units["TIC"])
    add_project_member(actor=admin, project=project, user=katia, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    sprints = []
    for title, goal, start, end in (
        (
            "Sprint 1 — Portal foundation",
            "Deliver authentication and a tested software foundation.",
            -28,
            -15,
        ),
        (
            "Sprint 2 — Digital requests",
            "Allow request submission and service tracking.",
            -7,
            6,
        ),
        ("Sprint 3 — Service management", "Provide indicators for the management team.", 7, 20),
        ("Sprint 4 — Protocol integration", "Integrate requests with the institutional protocol.", 21, 34),
    ):
        sprints.append(
            save_scrum(
                actor=admin,
                project=project,
                kind="sprints",
                values={
                    "title": title,
                    "goal": goal,
                    "start_date": context.today + timedelta(days=start),
                    "end_date": context.today + timedelta(days=end),
                },
            )
        )
    story_points = {
        "Citizen authentication": 5,
        "Digital service requests": 8,
        "Progress notifications": 5,
        "Team access control": 3,
        "Service dashboard": 8,
        "Protocol integration": 13,
        "Mobile-accessible portal": 5,
        "Service catalog search": 3,
    }
    # Each delivery has implementation and validation work, using the same lifecycle as the UI.
    stories = (
        (
            "Citizen authentication",
            "Citizens log in and out securely; expired sessions require reauthentication.",
            "Implement authentication and sessions",
            "Test login, logout, and expiration",
            0,
            ("done", "done"),
        ),
        (
            "Digital service requests",
            "Citizens submit valid requests and receive tracking numbers.",
            "Implement the request form and API",
            "Validate the request workflow",
            1,
            ("start", "wait"),
        ),
        (
            "Progress notifications",
            "Status changes notify citizens without duplicate messages.",
            "Integrate notification delivery",
            "Test retries and deduplication",
            1,
            ("block", ""),
        ),
        (
            "Team access control",
            "Agents access only requests authorized by their profiles.",
            "Implement profile-based permissions",
            "Validate isolation between profiles",
            1,
            ("done", "done"),
        ),
        (
            "Service dashboard",
            "Managers view request volume and response time by service.",
            "Implement service indicators",
            "Validate dashboard filters and totals",
            2,
            ("", ""),
        ),
        (
            "Protocol integration",
            "Requests generate institutional protocol numbers and support status queries.",
            "Implement the protocol API client",
            "Test the integration contract",
            3,
            ("", ""),
        ),
        (
            "Mobile-accessible portal",
            "Main workflows support keyboards and 390-pixel screens.",
            "Adapt forms for mobile devices",
            "Create a separate native application",
            None,
            ("", "cancel"),
        ),
        (
            "Service catalog search",
            "Citizens find services by name and category, with guidance when no results exist.",
            "Implement service search and filters",
            "Validate relevance and the empty-results state",
            None,
            ("", ""),
        ),
    )
    deliveries = []
    future_tasks = []
    for title, criteria, implementation, validation, sprint_index, actions in stories:
        item = save_scrum(
            actor=admin,
            project=project,
            kind="backlog",
            values={
                "title": title,
                "description": f"Service Portal software increment: {title.lower()}.",
                "acceptance_criteria": criteria,
                # Estimates feed Sprint commitment, burndown and velocity.
                "story_points": story_points[title],
            },
        )
        deliveries.append(item)
        start = (
            sprints[sprint_index].start_date
            if sprint_index is not None
            else context.today + timedelta(days=35)
        )
        end = (
            sprints[sprint_index].end_date if sprint_index is not None else context.today + timedelta(days=48)
        )
        for index, (task_title, action) in enumerate(zip((implementation, validation), actions, strict=True)):
            assignee = diego if index == 0 else katia
            task = create_task(
                actor=admin,
                project=project,
                parent=item.delivery,
                position=index,
                title=task_title,
                description=criteria,
                acceptance_criteria=criteria,
                assignee=assignee,
                start_date=start,
                due_date=end,
                priority="HIGH" if sprint_index == 1 else "NORMAL",
            )
            checklist = add_checklist_item(
                actor=assignee, task=task, title="Record acceptance criteria validation"
            )
            if action == "done":
                toggle_checklist_item(actor=assignee, item=checklist)
            if action in {"done", "wait"}:
                task = transition_task(actor=assignee, task=task, action="start")
            if action:
                note = {
                    "done": "Implementation reviewed and acceptance criteria validated in testing.",
                    "start": "Development in progress with team code review.",
                    "wait": "Awaiting form validation by the service department.",
                    "block": "Awaiting messaging service credentials in acceptance testing.",
                    "cancel": "Native application replaced by the responsive portal without additional installation.",
                }[action]
                task = transition_task(actor=assignee, task=task, action=action, justification=note)
                add_comment(actor=assignee, task=task, body=note)
            if sprint_index in {2, 3}:
                future_tasks.append(task)
        if sprint_index is not None:
            scrum_action(
                actor=admin,
                project=project,
                operation="allocate",
                item=item.pk,
                sprint=sprints[sprint_index].pk,
            )
        if actions == ("done", "done"):
            scrum_action(actor=admin, project=project, operation="complete", item=item.pk)
    # Sprint 1 is history: run it as of its last day.
    with patch("work.scrum_services.timezone.localdate", return_value=sprints[0].end_date):
        scrum_action(actor=admin, project=project, operation="start", sprint=sprints[0].pk)
        scrum_action(actor=admin, project=project, operation="close", sprint=sprints[0].pk)
    scrum_action(actor=admin, project=project, operation="start", sprint=sprints[1].pk)
    milestone = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="MILESTONE",
        parent=deliveries[-1].delivery,
        title="Integrated portal version acceptance",
        start_date=context.today + timedelta(days=40),
        due_date=context.today + timedelta(days=40),
        description="Increment review with the product owner.",
        acceptance_criteria="Requests, permissions, dashboard, and protocol demonstrated and accepted in testing.",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[0],
        successor=future_tasks[1],
        dependency_type="SS",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[2],
        successor=future_tasks[3],
        dependency_type="SS",
    )
    _save_reviewed_dependency(actor=admin, predecessor=future_tasks[3], successor=milestone)
    _seed_project_records(
        context,
        project,
        delivery=deliveries[1].delivery,
        estimated="60000.00",
        actual="18000.00",
        scope="Develop and validate portal increments, prioritized in the backlog and delivered in two-week sprints.",
        risk_title="Protocol API unavailable in acceptance testing",
        risk_response="Validate the API contract in Sprint 3 and reserve integration team support before Sprint 4.",
    )


def _seed_project_records(context, project, *, delivery, estimated, actual, scope, risk_title, risk_response):
    admin = context.users[SEED_OPERATOR_USERNAME]
    save_resource(
        actor=admin,
        project=project,
        kind="charter",
        values={
            "justification": project.description,
            "scope": scope,
            "sponsor": "Information and Communication Technology Directorate",
            "success_criteria": delivery.acceptance_criteria,
        },
    )
    for name, role, expectations in (
        ("ICT coordination", "Sponsor", "Deliveries accepted within the approved deadline and budget."),
        (
            "Operations team",
            "Support owner",
            "Procedures tested and knowledge transferred.",
        ),
        (
            "Portal user departments",
            "Service validator",
            "Service continuity during transition.",
        ),
    ):
        save_resource(
            actor=admin,
            project=project,
            kind="stakeholders",
            values={
                "name": name,
                "role": role,
                "expectations": expectations,
            },
        )
    cost = save_resource(
        actor=admin,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": delivery.title,
            "estimated": Decimal(estimated),
            "actual": Decimal(actual),
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="risks",
        values={
            "title": risk_title,
            "assessment": "Medium probability and high impact: may delay delivery acceptance.",
            "response": risk_response,
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="changes",
        values={
            "title": "Additional specialist support reserve",
            "justification": "Request technical support for delivery validation.",
            "scope_impact": "Specialist support during validation while preserving planned deliveries.",
            "schedule_impact": "No date changes; decision required before exercise execution.",
            "cost_impact": "Proposed increase of BRL 2,000.00, subject to manager approval.",
            "cost": cost,
            "proposed_estimated": Decimal(estimated) + Decimal("2000.00"),
        },
    )
    create_baseline(
        actor=admin,
        project=project,
        title="Reference acceptance schedule",
        justification="Record the WBS, milestones, and dependencies to compare project execution.",
    )


# Default templates let contract managers start renewal and procurement flows from the record.
FLOW_TEMPLATES = {
    "contract-renewal": (
        "Standard contract renewal",
        (
            (
                "ASSESS",
                "Assess the renewal need and supplier performance",
                5,
                "Check that the need remains, review the supplier's performance evaluations and open "
                "obligations, and record whether renewing still serves the unit.",
            ),
            (
                "PRICES",
                "Collect price research",
                10,
                "Gather current prices for the same scope and compare them with the contract's, "
                "showing that the renewal stays advantageous.",
            ),
            (
                "LEGAL",
                "Obtain the legal opinion",
                5,
                "Send the renewal file to the legal area, attach its opinion and settle any condition it "
                "sets before signing.",
            ),
            (
                "SIGN",
                "Sign the addendum",
                3,
                "Collect the signatures, then add the addendum that extends the term on the contract page.",
            ),
        ),
    ),
    "procurement": (
        "Standard procurement",
        (
            (
                "STUDY",
                "Prepare the preliminary technical study",
                10,
                "Describe the need, the alternatives considered and the chosen solution, with estimated "
                "quantities and costs.",
            ),
            (
                "TERMS",
                "Approve the terms of reference",
                5,
                "Write the object, requirements, acceptance criteria and obligations, and have the "
                "requesting area approve them.",
            ),
            (
                "NOTICE",
                "Publish the notice and receive bids",
                15,
                "Publish the notice through the procurement channel and collect the bids within the "
                "announced period.",
            ),
            (
                "AWARD",
                "Award and sign the contract",
                10,
                "Judge the bids, award the winner and sign the contract, then register it in Contracts.",
            ),
        ),
    ),
}


def _seed_flows_and_pools(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    contract_manager = AccessRole.objects.get(code=Role.CONTRACT_MANAGER)
    for flow_type, (name, steps) in FLOW_TEMPLATES.items():
        template = FlowTemplate(
            flow_type=flow_type,
            name=name,
            description="Synthetic acceptance template; each step is claimed by a contract manager.",
            safety_margin_days=5,
            is_default=True,
            active=True,
        )
        rows = [
            {
                "instance": FlowTemplateStep(
                    position=position,
                    code=code,
                    title=title,
                    required_role=contract_manager,
                    duration_days=days,
                    # Each step task says what to do (FIN-10), not "Step 1 of 4 of the flow…".
                    description=description,
                ),
                "predecessors": "",
            }
            for position, (code, title, days, description) in enumerate(steps, start=1)
        ]
        save_template(template, rows)
    # Unassigned work with a functional requirement can be claimed from the task pools.
    # Policies match the task unit exactly (work.permissions.task_pool_policy).
    for unit_code in ("TIC", "ADM"):
        for role in (Role.SERVICE_ARCHITECT, Role.CONTRACT_MANAGER):
            configure_pool_policy(
                actor=admin,
                unit=context.units[unit_code],
                required_role=AccessRole.objects.get(code=role),
                self_claim_enabled=True,
            )
