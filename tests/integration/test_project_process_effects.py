"""Module actions (business effects run as whoever performed a decision step) and project events starting
processes in their project."""

from datetime import timedelta
from xml.sax.saxutils import quoteattr

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, RoleAssignment
from governance import models as m
from governance.models import Product
from governance.services import bpms_engine as engine
from governance.services.bpms_compile import project_problems
from governance.services.releases import approve_version, create_version
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import acting, conditional, run_jobs
from tests.support.planning_helpers import plan_execution
from tests.support.project_processes import available, begin, model, step_task
from tests.support.project_processes import world as _fixture_world
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from work import services as work
from work.models import Task
from work.release_models import ReleaseDelivery, VersionProject

actors = _fixture_actors
process = _fixture_process
world = _fixture_world
release_actor = _fixture_release_actor
release_reviewer = _fixture_release_reviewer

pytestmark = pytest.mark.django_db


def effect(action, **values):
    entries = "".join(f"<govtic:param name={quoteattr(n)} value={quoteattr(v)} />" for n, v in values.items())
    inner = f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>"
    return element("serviceTask", "ST-0004", inner, name="Effect", govtic__action=action)


def run(w, actors, action, reviewer, **values):
    """Prepare (the member) → Review (``reviewer``) → the module ``action`` as whoever reviewed → end."""
    other = another(w.process, "EFX")
    available(actors, other, model(w.template, after=[effect(action, performedBy="UT-0003", **values)]))
    # Approval recodes the elements; the step the action names follows.
    instance = begin(
        w,
        process=other,
        responsibilities={"executor": f"user:{w.member.pk}", "reviewer": f"user:{reviewer.pk}"},
    )
    work.transition_task(actor=w.member, task=_filled(step_task(instance, "Prepare")), target_status="DONE")
    run_jobs()
    work.transition_task(actor=reviewer, task=_filled(step_task(instance, "Review")), target_status="DONE")
    run_jobs()
    instance.refresh_from_db()
    return instance


def _filled(task):
    Task.objects.filter(pk=task.pk).update(custom_values={"notes": "Ready", "verdict": "Approve"})
    task.refresh_from_db()
    return task


def milestone(w, title="Go-live"):
    day = timezone.localdate() + timedelta(days=10)
    return Task.objects.create(
        project=w.project,
        parent=w.delivery,
        title=title,
        structure_type="MILESTONE",
        unit=w.unit,
        assignee=w.member,
        created_by=w.manager,
        start_date=day,
        due_date=day,
    )


def effects(instance):
    return AuditEvent.objects.filter(object_id=str(instance.pk), action="WORKFLOW_BPMS_EFFECT")


def test_a_milestone_is_marked_done_as_whoever_performed_the_decision(world, actors):
    w = world
    go_live = milestone(w)
    instance = run(w, actors, "markMilestoneDone", w.manager, milestone="go-live")  # by its title, any case
    assert instance.state == "COMPLETED", list(instance.incidents.values_list("message", flat=True))
    go_live.refresh_from_db()
    assert (go_live.status, go_live.updated_by) == ("DONE", w.manager)
    assert go_live.status_note == "Closed by the process EFX."
    recorded = effects(instance).get()
    assert recorded.actor == w.manager
    token = instance.tokens.get(element_id=_effect_id(instance))
    assert recorded.metadata == {
        "key": f"bpms-effect:{token.pk}",
        "action": "markMilestoneDone",
        "element": _step_id(instance, "Review"),
    }
    # The milestone's own audited change names the performer, not the engine nor the process owner.
    change = AuditEvent.objects.filter(object_id=str(go_live.pk), action="UPDATE").latest("id")
    assert change.actor == w.manager


def _step_id(instance, name):
    return next(i for i, node in instance.deployment.graph["nodes"].items() if node["name"] == name)


def _effect_id(instance):
    return _step_id(instance, "Effect")


def test_a_performer_without_the_modules_permission_gets_an_incident_and_a_retry_runs_it_once(world, actors):
    w = world
    go_live = milestone(w)
    # The operator reviews but neither holds the milestone nor manages the project; the owner's rights don't count.
    instance = run(w, actors, "markMilestoneDone", w.operator, milestone="Go-live")
    incident = instance.incidents.get()
    assert (incident.kind, incident.message) == (
        "SERVICE",
        "Only the current person responsible or the project manager can perform this action.",
    )
    go_live.refresh_from_db()
    assert go_live.status == "TODO" and not effects(instance).exists()

    Task.objects.filter(pk=go_live.pk).update(assignee=w.operator)
    engine.retry(w.owner, incident)
    run_jobs()
    instance.refresh_from_db()
    go_live.refresh_from_db()
    assert (instance.state, go_live.status, go_live.updated_by) == ("COMPLETED", "DONE", w.operator)
    assert effects(instance).count() == 1

    # The same token runs its effect once: its key was recorded before the module was called.
    token = instance.tokens.filter(element_id=_effect_id(instance), state="DONE").get()
    Task.objects.filter(pk=go_live.pk).update(status="TODO", closed_at=None)
    params = instance.deployment.graph["nodes"][_effect_id(instance)]["action"]["params"]
    with transaction.atomic():
        assert engine.SERVICES["markMilestoneDone"](token, params) is None
    go_live.refresh_from_db()
    assert go_live.status == "TODO" and effects(instance).count() == 1


def test_a_milestone_the_project_lacks_is_a_service_incident(world, actors):
    w = world
    instance = run(w, actors, "markMilestoneDone", w.manager, milestone="Go-live")
    assert instance.incidents.get().message == "The project has no milestone “Go-live”."


@pytest.fixture
def release_delivery(world, release_actor, release_reviewer):
    w = world
    product = Product.objects.create(
        name="X",
        description="Product",
        purpose="Serve citizens",
        unit=w.unit,
        owner=release_actor,
        expected_results="Digital service",
    )
    version = create_version(actor=release_actor, target=product, label="1.0.0")
    approve_version(actor=release_reviewer, version=version)
    contribution = VersionProject.objects.create(version=version, project=w.project)
    return ReleaseDelivery.objects.create(contribution=contribution, task=w.delivery)


def test_the_release_delivery_of_the_process_delivery_is_accepted_as_its_reviewer(
    world, actors, release_delivery
):
    w = world
    # The project manager who reviews also reads the released version.
    RoleAssignment.objects.create(user=w.manager, role_id="RELEASE_TEST", unit=w.unit)
    instance = run(w, actors, "acceptReleaseDelivery", w.manager, notes="Reviewed: {verdict}")
    assert instance.state == "COMPLETED", list(instance.incidents.values_list("message", flat=True))
    release_delivery.refresh_from_db()
    assert (release_delivery.accepted_by, release_delivery.acceptance_notes) == (
        w.manager,
        "Reviewed: Approve",
    )


def test_a_reviewer_outside_the_release_scope_cannot_accept_it(world, actors, release_delivery):
    w = world
    instance = run(w, actors, "acceptReleaseDelivery", w.manager, notes="Reviewed")
    assert instance.incidents.get().message == "The version item is not available in its scope."
    release_delivery.refresh_from_db()
    assert release_delivery.accepted_at is None


def test_module_actions_run_in_projects_and_name_a_decision_step(world, actors):
    from governance.services.bpms_compile import compile_model, problems

    w = world
    graph = compile_model(
        model(w.template, after=[effect("markMilestoneDone", performedBy="UT-0003", milestone="Go-live")]),
        unit=w.unit,
    )
    assert project_problems(graph) == []
    found = problems(
        model(w.template, after=[effect("acceptReleaseDelivery", performedBy="SE-0001")]), unit=w.unit
    )
    texts = [problem["text"] for problem in found]
    assert any("Fill in: Acceptance notes." in text for text in texts)
    assert any("“SE-0001” is not a user or manual task of this process." in text for text in texts)


# Project events --------------------------------------------------------------------------------


def on_event(object_type, trigger):
    """Started by the project event, then Accept (the project manager's) → end."""
    start = element(
        "startEvent",
        "SE-0801",
        conditional("SE-0801"),
        govtic__objectType=object_type,
        govtic__trigger=trigger,
    )
    return lambda w: definitions(
        chain(
            start,
            ("userTask", "UT-0802", {"name": "Accept", "govtic__performer": f"user:{w.manager.pk}"}),
            ("endEvent", "EE-0809"),
        )
    )


def complete_delivery(w):
    """The delivery's only activity is done: its rollup completes the delivery."""
    today = timezone.localdate()
    build = Task.objects.create(
        project=w.project,
        parent=w.delivery,
        title="Build",
        unit=w.unit,
        assignee=w.member,
        created_by=w.manager,
        start_date=today,
        due_date=today,
    )
    with acting(w.member):
        work.transition_task(actor=w.member, task=build, target_status="DONE")
    w.delivery.refresh_from_db()
    assert w.delivery.status == "DONE"


@pytest.mark.parametrize("project_use", [True, False])
def test_a_completed_delivery_starts_a_project_instance_under_it_when_the_version_may(
    world, actors, project_use
):
    w = world
    other = another(w.process, "EVT")
    deployment = available(actors, other, on_event("work.task", "delivered")(w))
    m.ProcessDeployment.objects.filter(pk=deployment.pk).update(project_use=project_use)
    assert project_problems(deployment.graph) == []  # a project event starts it in a project
    complete_delivery(w)
    run_jobs()
    instance = other.instances.get()
    assert (instance.subject_id, instance.started_by) == (str(w.delivery.pk), w.member)
    task = step_task(instance, "Accept")
    if project_use:
        assert (instance.project, instance.project_parent) == (w.project, w.delivery)
        assert (task.project, task.parent) == (w.project, w.delivery)
        # Its own task reopened the delivery; done, the delivery completes again but starts the process once.
        with acting(w.manager):
            work.transition_task(actor=w.manager, task=task, target_status="DONE")
        run_jobs()
        w.delivery.refresh_from_db()
        assert w.delivery.status == "DONE" and other.instances.count() == 1
    else:
        assert (instance.project, task.project) == (None, None)


def test_a_reached_milestone_starts_a_project_instance(world, actors):
    w = world
    other = another(w.process, "EVT")
    available(actors, other, on_event("work.task", "milestone")(w))
    go_live = milestone(w)
    with acting(w.member):
        work.transition_task(actor=w.member, task=go_live, target_status="DONE")
    run_jobs()
    instance = other.instances.get()
    assert (instance.project, instance.project_parent, instance.subject_id) == (
        w.project,
        w.delivery,
        str(go_live.pk),
    )


def test_a_project_status_change_starts_a_project_instance_under_its_delivery(world, actors):
    w = world
    other = another(w.process, "EVT")
    available(actors, other, on_event("work.project", "state:status:ACTIVE")(w))
    today = timezone.localdate()
    project = work.create_project(
        actor=w.manager,
        code="PRJ-2",
        title="Second",
        description="Another rollout",
        manager=w.manager,
        unit=w.unit,
        planned_start=today,
        planned_end=today + timedelta(days=90),
        approach="TRADITIONAL",
    )
    plan_execution(project=project)
    # The first delivery is done: the first open one takes the process.
    first = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
    second = Task.objects.create(
        project=project,
        title="Second delivery",
        structure_type="PACKAGE",
        unit=w.unit,
        position=5,
        assignee=w.manager,
    )
    Task.objects.filter(pk=first.pk).update(status="DONE", closed_at=timezone.now())
    with acting(w.manager):
        work.transition_project(actor=w.manager, project=project, target_status="ACTIVE")
    run_jobs()
    instance = other.instances.get()
    assert (instance.project, instance.project_parent) == (project, second)
    assert step_task(instance, "Accept").project == project


def test_a_version_started_only_on_project_events_is_not_offered_to_start_by_hand(world, actors, client):
    w = world
    other = another(w.process, "EVT")
    available(actors, other, on_event("work.task", "delivered")(w))
    assert list(engine.project_processes(w.manager, w.project)) == [w.process]
    assert engine.can_start_in_project(w.manager, other, w.project) == (
        "This process starts only on project events, not by a person."
    )
    client.force_login(w.manager)
    url = reverse("management:project-process-start", args=[w.project.pk])
    page = client.get(url, {"process": str(other.pk)})
    assert page.status_code == 200 and "EVT" not in page.content.decode()


def test_a_closed_project_starts_nothing_on_its_status_change(world, actors):
    w = world
    other = another(w.process, "EVT")
    available(actors, other, on_event("work.project", "state:status:CANCELLED")(w))
    today = timezone.localdate()
    project = work.create_project(
        actor=w.manager,
        code="PRJ-3",
        title="Dropped",
        description="Not needed",
        manager=w.manager,
        unit=w.unit,
        planned_start=today,
        planned_end=today + timedelta(days=90),
        approach="TRADITIONAL",
    )
    with acting(w.manager):
        work.transition_project(
            actor=w.manager, project=project, target_status="CANCELLED", justification="Not needed"
        )
    results = run_jobs()
    assert not other.instances.exists()
    assert {"skipped": "Processes start only in planned or active projects."} in results


def test_a_fixed_performer_off_the_team_skips_the_project_event(world, actors):
    w = world
    other = another(w.process, "EVT")
    available(actors, other, on_event("work.task", "delivered")(w).replace(f"user:{w.manager.pk}", "owner"))
    complete_delivery(w)
    results = run_jobs()
    assert not other.instances.exists()
    assert any("to the project team before starting this process." in r.get("skipped", "") for r in results)


def test_a_process_task_lands_under_a_completed_delivery_without_tasks_and_reopens_it(world):
    w = world
    Task.objects.filter(pk=w.delivery.pk).update(status="DONE", closed_at=timezone.now())
    instance = begin(w)
    assert step_task(instance, "Prepare").parent == w.delivery
    w.delivery.refresh_from_db()
    assert w.delivery.status != "DONE"


def test_an_operator_starts_a_project_event_for_a_record_as_the_event_would(world, actors):
    w = world
    complete_delivery(w)  # before the process exists: the event was missed
    other = another(w.process, "EVT")
    deployment = available(actors, other, on_event("work.task", "delivered")(w))
    start = deployment.graph["starts"][0]
    instance = engine.start(w.owner, other, element_id=start, subject=w.delivery)
    assert (instance.project, instance.project_parent) == (w.project, w.delivery)
    # Once per delivery while that instance is open (or completed); after a cancel it may start again.
    with pytest.raises(ValidationError, match="already started this process"):
        engine.start(w.owner, other, element_id=start, subject=w.delivery)
    engine.cancel(w.owner, instance, reason="Started by mistake")
    run_jobs()
    again = engine.start(w.owner, other, element_id=start, subject=w.delivery)
    assert again != instance and again.project == w.project


@pytest.mark.parametrize("project_use", [True, False])
def test_an_empty_delivery_closed_with_its_project_starts_nothing(world, actors, project_use):
    w = world
    other = another(w.process, "EVT")
    deployment = available(actors, other, on_event("work.task", "delivered")(w))
    m.ProcessDeployment.objects.filter(pk=deployment.pk).update(project_use=project_use)
    with acting(w.manager):
        work.transition_project(actor=w.manager, project=w.project, target_status="COMPLETED")
    w.delivery.refresh_from_db()
    assert w.delivery.status == "DONE"  # closed with the project
    results = run_jobs()
    assert not other.instances.exists()
    assert {"skipped": "The delivery was closed with its project."} in results
