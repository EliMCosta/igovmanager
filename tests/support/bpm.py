from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.release_models import DeploymentTarget, Release, ReleaseItem, ReleaseStage, StageItem
from governance.services import bpm
from governance.services.oversight import assess_change, decide_change
from governance.services.releases import accept_stage, approve_release, start_execution
from integrations.release_models import ReleaseExecutor
from integrations.release_transport import resolve_execution
from tests.support.governance_oversight import join_change_board
from tests.support.planning_helpers import plan_execution, plan_source_execution
from work import services as work


@pytest.fixture
def actors(user_factory, unit):
    role = AccessRole.objects.create(code="BPM_TEST", name="Process delivery test")
    role.capabilities.add(*Capability.objects.all())
    actors = user_factory(role=None), user_factory(role=None)
    for actor in actors:
        RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    return actors


@pytest.fixture
def process(actors, unit):
    return m.ITProcess.objects.create(
        code="BPM",
        name="Case handling",
        description="Requests wait in a queue",
        purpose="Respond within two days",
        inputs="Request",
        outputs="Decision",
        unit=unit,
        owner=actors[0],
        category=m.ReferenceValue.objects.get_or_create(
            kind="PROCESS_CATEGORY", code="BPM", defaults={"label": "Management"}
        )[0],
        next_review=timezone.localdate() + timedelta(days=90),
    )


def another(process, code):
    """A second process of the same unit and owner, e.g. one that ``process`` calls or messages."""
    return m.ITProcess.objects.create(
        code=code,
        name=f"{code} handling",
        description=process.description,
        purpose=process.purpose,
        inputs=process.inputs,
        outputs=process.outputs,
        unit=process.unit,
        owner=process.owner,
        category=process.category,
        next_review=process.next_review,
    )


def start(actor, process):
    cycle = bpm.start(
        actor,
        process,
        title="Reduce waiting",
        problem="Repeated entry",
        expected_outcome="Respond within two days",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    cycle.refresh_from_db()
    return bpm.update_analysis(
        actor,
        cycle,
        version=cycle.version,
        values={
            "analysis": "Owner interview: repeated validation",
            "baseline_evidence": "Five-day average from case register",
        },
    )


def approve(author, reviewer, revision):
    revision = bpm.model_decision(author, revision, "submit", "", revision.version)
    return bpm.model_decision(
        reviewer, revision, "approve", "Reviewed with process participants", revision.version
    )


def designed(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    return cycle, delivery


def planned_critical(actors, process, unit, xml=None):
    """A planned critical process whose TO BE was approved: its version waits for release."""
    owner, reviewer = actors
    join_change_board(unit, reviewer)
    m.ITProcess.objects.filter(pk=process.pk).update(
        lifecycle=m.Lifecycle.PLANNED, criticality=m.Criticality.CRITICAL
    )
    process.refresh_from_db()
    cycle = start(owner, process)
    delivery = bpm.refer(owner, cycle, kind="task", reason="Train the team", create=True)
    revision = cycle.revisions.get(purpose="TO_BE")
    if xml:
        revision = bpm.save_revision(owner, revision, xml=xml, version=revision.version)
    approve(owner, reviewer, revision)
    cycle.refresh_from_db()
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=owner, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=owner, task=task, target_status="DONE")
    return cycle


def release_version(owner, reviewer, process, version):
    unit = process.unit
    now = timezone.now()
    executor = ReleaseExecutor.objects.create(unit=unit, name="Process office", manual=True)
    release = Release.objects.create(
        code="PRC-1",
        title="Case handling 1.0",
        unit=unit,
        owner=owner,
        justification="New process",
        acceptance_criteria="Pilot accepted",
        communication="Notify the teams",
        deployment_plan="Publish the procedure and train",
        rollback_plan="Suspend the process",
    )
    item = ReleaseItem.objects.create(release=release, version=version)
    change = m.ChangeAssessment.objects.create(
        title="Bring case handling into force",
        description="New process",
        unit=unit,
        owner=owner,
        requester=owner,
        change_type=m.ReferenceValue.objects.get(kind="CHANGE_TYPE", code="NORMAL"),
        planned_start=now - timedelta(minutes=5),
        planned_end=now + timedelta(hours=2),
        likelihood=1,
    )
    change.target_nodes.add(process.topology_node)
    stages = []
    for position, environment in ((1, "TEST"), (2, "PRODUCTION")):
        stage = ReleaseStage.objects.create(
            release=release,
            position=position,
            title=f"{environment.title()} stage",
            target=DeploymentTarget.objects.create(unit=unit, environment=environment, audience="General"),
            executor=executor,
            change=change if environment == "PRODUCTION" else None,
            planned_start=now - timedelta(minutes=1),
            planned_end=now + timedelta(hours=1),
        )
        StageItem.objects.create(stage=stage, item=item)
        stages.append(stage)
    change = decide_change(
        assess_change(change, owner, reviewer), reviewer, approve=True, notes="CAB approved"
    )
    approve_release(actor=owner, release=release)
    plan_source_execution(release)
    plan_source_execution(change)
    return stages, change


def run_stage(owner, stage, notes):
    start_execution(actor=owner, stage=stage)
    resolve_execution(
        actor=owner,
        stage=stage,
        status="SUCCEEDED",
        notes=notes,
        performed_by="Process office",
        performed_at=timezone.now(),
    )
    return accept_stage(actor=owner, stage=stage, notes=notes)
