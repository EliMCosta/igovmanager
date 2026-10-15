from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from governance import models as m
from governance.release_models import (
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
)
from governance.services import bpm
from governance.services.oversight import assess_change, decide_change
from governance.services.releases import (
    accept_stage,
    approve_release,
    create_version,
    readiness,
    start_execution,
    validate_rollback,
)
from integrations.release_models import ReleaseExecutor
from integrations.release_transport import resolve_execution
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve, designed, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import simple
from tests.support.governance_oversight import join_change_board
from tests.support.planning_helpers import plan_execution, plan_source_execution
from work import services as work

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


@pytest.fixture
def critical(actors, process, unit, settings):
    """A planned critical process whose TO BE was approved: its version waits for release."""
    settings.RELEASE_CALLBACK_BASE_URL = ""
    return _planned_critical(actors, process, unit)


def _planned_critical(actors, process, unit, xml=None):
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


def _release(owner, reviewer, process, version):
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


def _run(owner, stage, notes):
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


def test_critical_process_goes_live_by_normal_change_and_production_acceptance(actors, process, critical):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    assert (version.state, version.label) == (ItemVersion.State.READY, critical.selected.semver)
    assert version.content == {"model_digest": critical.selected.digest}
    assert version.approved_by == reviewer
    with pytest.raises(ValidationError):
        create_version(actor=owner, target=process, label="9.0.0")

    (pilot, production), change = _release(owner, reviewer, process, version)
    _run(owner, pilot, "Pilot accepted by the team")
    process.refresh_from_db()
    assert process.lifecycle == m.Lifecycle.PLANNED  # a pilot does not bring it into force

    _run(owner, production, "Procedure in force")
    process.refresh_from_db()
    critical.refresh_from_db()
    change.refresh_from_db()
    assert process.lifecycle == m.Lifecycle.ACTIVE
    assert bpm.latest_baseline(process) == critical.selected
    assert critical.state == "MEASURE"
    assert change.status == m.ChangeStatus.IMPLEMENTED
    assert not m.ChangeAssessment.objects.filter(owner_authorized_process=process).exists()
    production.refresh_from_db()
    with pytest.raises(ValidationError, match="not rolled back"):
        validate_rollback(production, owner)


def test_production_needs_a_normal_change_and_the_process_owner_as_acceptor(actors, process, critical):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    (pilot, production), change = _release(owner, reviewer, process, version)
    m.ChangeAssessment.objects.filter(pk=change.pk).update(operational_class="STANDARD")
    production.refresh_from_db()
    blockers = [str(issue) for issue in readiness(production)["blockers"]]
    assert "A process version goes live only through a normal change." in blockers
    ReleaseStage.objects.filter(pk=pilot.pk).update(acceptance_owner=reviewer)
    pilot.refresh_from_db()
    assert f"The process owner accepts the stages of {process.name}." in [
        str(issue) for issue in readiness(pilot)["blockers"]
    ]


def test_a_process_made_critical_after_its_design_registers_its_version(actors, process):
    owner = actors[0]
    cycle, _delivery = designed(actors, process)
    assert not ItemVersion.objects.filter(process=process).exists()
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.CRITICAL)
    cycle.refresh_from_db()
    cycle = bpm.transition(owner, cycle, "register_version", evidence="Now critical", version=cycle.version)
    assert ItemVersion.objects.get(process=process).process_revision == cycle.selected


def test_pages_guide_the_release_and_show_the_version_in_force(actors, process, critical, client):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    client.force_login(owner)
    cycle_page = client.get(reverse("management:bpm-cycle", args=[critical.pk])).content.decode()
    assert "Release the version" in cycle_page
    assert 'id="decision-adopt"' not in cycle_page
    record = client.get(reverse("management:release-record", args=["versions", version.pk]))
    assert record.status_code == 200
    for name, pk in (("bpm-model", critical.selected_id), ("bpm-workspace", process.pk)):
        assert client.get(reverse(f"management:{name}", args=[pk])).status_code == 200
    (pilot, production), _change = _release(owner, reviewer, process, version)
    _run(owner, pilot, "Pilot accepted")
    _run(owner, production, "In force")
    detail = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert "Version in force" in detail and critical.selected.semver in detail
    assert "Normal change and release" in detail


def test_an_executable_critical_version_is_live_once_production_is_accepted(actors, process, unit, settings):
    settings.RELEASE_CALLBACK_BASE_URL = ""
    owner, reviewer = actors
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "owner"}))
    cycle = _planned_critical(actors, process, unit, xml=xml)
    deployment = m.ProcessDeployment.objects.get(revision=cycle.selected)
    version = ItemVersion.objects.get(process_revision=cycle.selected)
    (pilot, production), _change = _release(owner, reviewer, process, version)
    _run(owner, pilot, "Pilot accepted")
    assert not deployment.is_live
    _run(owner, production, "In force")
    assert deployment.is_live
