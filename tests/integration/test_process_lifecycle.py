from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from governance import models as m
from governance.services import bpm
from governance.services.portfolio import transition_lifecycle
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve, start
from tests.support.bpm import designed as designed
from tests.support.bpm import process as _fixture_process
from tests.support.planning_helpers import plan_execution
from work import services as work

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


def _finish(actor, delivery):
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=actor, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=actor, task=task, target_status="DONE")


def _designed_new(actors, process):
    """A planned process is designed straight away: no AS IS of a practice that does not exist."""
    author, reviewer = actors
    cycle = start(author, process)
    assert cycle.state == "DESIGN" and not cycle.baseline_id
    delivery = bpm.refer(author, cycle, kind="task", reason="Train the team", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    return cycle, delivery


def test_lifecycle_changes_only_through_its_transitions(actors, process, client):
    owner = actors[0]
    client.force_login(owner)
    page = client.get(reverse("management:process-edit", args=[process.pk])).content.decode()
    assert 'name="lifecycle"' not in page
    api = f"/api/v1/portfolio/processes/{process.pk}/"
    assert client.patch(api, {"lifecycle": "RETIRED"}, content_type="application/json").status_code == 400
    assert client.delete(api).status_code == 405
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.PLANNED)
    process.refresh_from_db()
    with pytest.raises(ValidationError):
        transition_lifecycle(process, owner, m.Lifecycle.ACTIVE)


def test_owner_adoption_brings_a_planned_process_into_force_as_a_standard_change(actors, process):
    owner = actors[0]
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.PLANNED)
    process.refresh_from_db()
    cycle, delivery = _designed_new(actors, process)
    _finish(owner, delivery)
    cycle = bpm.transition(owner, cycle, "adopt", evidence="Team trained", version=cycle.version)
    process.refresh_from_db()
    assert cycle.state == "MEASURE" and process.lifecycle == m.Lifecycle.ACTIVE
    change = m.ChangeAssessment.objects.get(owner_authorized_process=process)
    assert (change.operational_class, change.status) == ("STANDARD", m.ChangeStatus.IMPLEMENTED)
    assert list(change.target_nodes.all()) == [process.topology_node]
    assert change.decision_by == owner and change.implementation_notes == "Team trained"


def test_critical_process_is_not_adopted_by_its_owner(actors, process, unit):
    owner = actors[0]
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.CRITICAL)
    cycle, delivery = designed(actors, process)
    assert cycle.approval_snapshot["critical"] is True
    _finish(owner, delivery)
    # Lowering the criticality after the design approval does not skip the board.
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.LOW)
    cycle.refresh_from_db()
    assert not bpm.may_adopt(owner, cycle)
    with pytest.raises(ValidationError, match="normal change"):
        bpm.transition(owner, cycle, "adopt", evidence="Done", version=cycle.version)


def test_managing_a_critical_service_makes_a_process_critical(process, unit):
    assert not bpm.requires_change(process)
    service = m.Service.objects.create(
        name="Payments",
        description="Payments",
        unit=unit,
        criticality=m.Criticality.CRITICAL,
        service_type=m.ServiceType.TECHNICAL,
    )
    process.managed_services.add(service)
    assert bpm.requires_change(process)


def test_owner_retires_a_process_that_is_not_critical(actors, process):
    owner, other = actors
    cycle = start(owner, process)
    transition_lifecycle(process, owner, m.Lifecycle.RETIRING, reason="Merged into service desk")
    with pytest.raises(ValidationError):
        bpm.start(
            owner,
            process,
            title="Late",
            problem="Late",
            expected_outcome="Late",
            due_date=timezone.localdate() + timedelta(days=5),
        )
    with pytest.raises(ValidationError, match="open improvement cycle"):
        transition_lifecycle(process, owner, m.Lifecycle.RETIRED, reason="Merged")
    bpm.transition(owner, cycle, "cancel", evidence="Merged", version=cycle.version)
    with pytest.raises(ValidationError, match="owner"):
        transition_lifecycle(process, other, m.Lifecycle.RETIRED, reason="Merged")
    process = transition_lifecycle(process, owner, m.Lifecycle.RETIRED, reason="Merged")
    assert process.lifecycle == m.Lifecycle.RETIRED
    change = m.ChangeAssessment.objects.get(owner_authorized_process=process)
    assert change.status == m.ChangeStatus.IMPLEMENTED and change.implementation_notes == "Merged"


def test_critical_process_retires_by_an_implemented_normal_change(actors, process, unit):
    owner = actors[0]
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.CRITICAL)
    process.refresh_from_db()
    transition_lifecycle(process, owner, m.Lifecycle.RETIRING, reason="Replaced")
    with pytest.raises(ValidationError, match="normal change"):
        transition_lifecycle(process, owner, m.Lifecycle.RETIRED, reason="Replaced")
    start_at = timezone.now() - timedelta(days=1)
    change = m.ChangeAssessment.objects.create(
        title="Retire case handling",
        description="Retire",
        unit=unit,
        owner=owner,
        change_type=m.ReferenceValue.objects.get(kind="CHANGE_TYPE", code="NORMAL"),
        planned_start=start_at,
        planned_end=start_at + timedelta(hours=1),
        likelihood=1,
    )
    change.target_nodes.add(process.topology_node)
    m.ChangeAssessment.objects.filter(pk=change.pk).update(status=m.ChangeStatus.IMPLEMENTED)
    process = transition_lifecycle(process, owner, m.Lifecycle.RETIRED, reason="Replaced", change=change)
    assert process.lifecycle == m.Lifecycle.RETIRED
    assert not m.ChangeAssessment.objects.filter(owner_authorized_process=process).exists()


@pytest.mark.postgres
def test_a_lifecycle_change_locks_the_graph_before_the_process_row(actors, process):
    """graph → process row, as the process engine: retiring (which records the owner's change) never
    waits for the graph while holding the row."""
    from tests.support.lock_order import GRAPH_LOCK, advisory, requested_in_order, row_lock

    owner = actors[0]
    with requested_in_order(
        advisory(GRAPH_LOCK), row_lock("governance_itprocess"), "process row locked before the graph"
    ):
        process = transition_lifecycle(process, owner, m.Lifecycle.RETIRING, reason="Merged")
        transition_lifecycle(process, owner, m.Lifecycle.RETIRED, reason="Merged")
