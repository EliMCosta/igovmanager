"""The light path: a list of steps of a non-critical process, published by its owner (bpm.steps_draft …)."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from core.models import AuditEvent, Notification
from governance import models as m
from governance.services import bpm, bpm_steps
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import simple
from tests.support.bpms import implement
from work.models import Task, TaskStatus

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


def step(code, name, *predecessors, performer="owner"):
    return {"code": code, "name": name, "performer": performer, "predecessors": list(predecessors)}


def planned(process):
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.PLANNED)
    process.refresh_from_db()
    return process


def saved(actor, revision, *steps):
    return bpm.save_steps(actor, revision, steps=list(steps), responsibilities=[], version=revision.version)


def test_steps_draft_opens_a_light_cycle_in_design_with_a_list_of_steps(actors, process):
    owner, author = actors
    revision = bpm.steps_draft(author, process)

    cycle = revision.cycle
    assert (cycle.light, cycle.state, cycle.created_by, cycle.owner) == (True, "DESIGN", author, owner)
    assert (revision.purpose, revision.state, revision.parent) == ("TO_BE", "DRAFT", None)
    steps, _responsibilities, problems, _frame = bpm_steps.steps_from_xml(revision.xml)
    assert problems == []
    assert [(s["name"], s["performer"]) for s in steps] == [(process.name, "owner")]
    # Asking again edits the same draft: one open cycle per process.
    assert bpm.steps_draft(owner, process) == revision


def test_steps_draft_needs_update_rights(actors, process, user_factory):
    with pytest.raises(PermissionDenied):
        bpm.steps_draft(user_factory(), process)


def test_steps_draft_reuses_the_draft_of_an_open_cycle(actors, process):
    owner, _author = actors
    cycle = start(owner, planned(process))  # a planned process is designed from the start
    draft = cycle.revisions.get(purpose="TO_BE")

    assert bpm.steps_draft(owner, process) == draft
    assert m.ProcessCycle.objects.filter(process=process).count() == 1


def test_steps_draft_refuses_an_improvement_past_design(actors, process):
    cycle, _delivery = implement(actors, planned(process), simple())

    with pytest.raises(ValidationError) as caught:
        bpm.steps_draft(actors[0], process)
    error = caught.value.error_list[0]
    assert error.messages == ["An improvement is under way: finish it first."]
    assert error.params["url"] == reverse("management:bpm-cycle", args=[cycle.pk])


def test_save_steps_keeps_the_version_lock_and_the_profile(actors, process):
    owner, _author = actors
    revision = bpm.steps_draft(owner, process)
    stale = revision.version

    revision = saved(owner, revision, step("", "Receive"), step("", "Decide", "Step_1"))
    assert [s["name"] for s in bpm_steps.steps_from_xml(revision.xml)[0]] == ["Receive", "Decide"]
    with pytest.raises(ValidationError, match="Another editor saved this model"):
        bpm.save_steps(owner, revision, steps=[step("", "Late")], responsibilities=[], version=stale)

    # A model that is not a list of steps changes into one only when the caller confirms it.
    full = start(owner, planned(m.ITProcess.objects.create(**_copy(process, "FULL"))))
    model = full.revisions.get(purpose="TO_BE")
    with pytest.raises(ValidationError, match="not a list of steps"):
        saved(owner, model, step("", "Receive"))
    converted = bpm.save_steps(
        owner, model, steps=[step("", "Receive")], responsibilities=[], version=model.version, convert=True
    )
    assert bpm_steps.steps_from_xml(converted.xml)[2] == []


def _copy(process, code):
    fields = ("description", "purpose", "inputs", "outputs", "unit", "owner", "category", "next_review")
    return {"code": code, "name": f"{code} handling", **{name: getattr(process, name) for name in fields}}


def test_publish_eligibility_names_every_reason(actors, process):
    owner, author = actors
    revision = saved(owner, bpm.steps_draft(owner, process), step("", "Receive"))
    assert bpm.publish_eligibility(owner, revision) == []

    assert bpm.publish_eligibility(author, revision) == [
        "Only the process owner publishes a list of steps without review."
    ]
    revision = saved(owner, revision, step("", "Receive", performer="role:999999"))
    code = bpm_steps.steps_from_xml(revision.xml)[0][0]["code"]
    assert bpm.publish_eligibility(owner, revision) == [
        f"Receive ({code}): No active access role has this id."
    ]
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.CRITICAL)
    assert "This process is critical: its versions go through review and a release." in (
        bpm.publish_eligibility(owner, m.ProcessModelRevision.objects.get(pk=revision.pk))
    )


def test_publish_eligibility_refuses_a_model_outside_the_steps_profile(actors, process):
    owner, _author = actors
    cycle = start(owner, planned(process))
    reasons = bpm.publish_eligibility(owner, cycle.revisions.get(purpose="TO_BE"))
    assert "The model has no executable process." in reasons


def test_owner_publishes_a_planned_process_into_force(actors, process, django_capture_on_commit_callbacks):
    owner, _author = actors
    revision = bpm.steps_draft(owner, planned(process))
    revision = saved(owner, revision, step("", "Receive"), step("", "Decide", "Step_1"))

    with django_capture_on_commit_callbacks(execute=True):
        revision = bpm.publish(owner, revision, version=revision.version, note="Agreed with the team")

    cycle = m.ProcessCycle.objects.get(pk=revision.cycle_id)
    process.refresh_from_db()
    assert (revision.state, revision.approved_by, revision.submitted_by) == ("APPROVED", owner, owner)
    assert revision.evidence.startswith(
        "Published by the process owner without independent review (simplified process)."
    )
    assert (cycle.state, cycle.selected) == ("CLOSED", revision)
    assert process.lifecycle == m.Lifecycle.ACTIVE
    assert bpm.latest_baseline(process) == revision
    assert revision.deployment.is_live
    change = m.ChangeAssessment.objects.get(owner_authorized_process=process)
    assert (change.operational_class, change.status) == ("STANDARD", m.ChangeStatus.IMPLEMENTED)
    assert AuditEvent.objects.filter(
        action="WORKFLOW_BPM_PUBLISHED_LIGHT", object_id=str(cycle.pk), actor=owner
    ).exists()
    # Nothing is left to measure or verify: no task stays open for the cycle.
    assert not Task.objects.filter(source_object_id=str(cycle.pk)).exclude(
        status__in=[TaskStatus.DONE, TaskStatus.CANCELLED]
    )


def test_publish_refuses_whoever_is_not_eligible(actors, process):
    owner, author = actors
    revision = saved(owner, bpm.steps_draft(owner, process), step("", "Receive"))
    with pytest.raises((ValidationError, PermissionDenied)):
        bpm.publish(author, revision, version=revision.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT"


def test_author_asks_the_owner_to_publish(actors, process, django_capture_on_commit_callbacks):
    owner, author = actors
    revision = saved(author, bpm.steps_draft(author, process), step("", "Receive"))

    with django_capture_on_commit_callbacks(execute=True):
        bpm.request_publication(author, revision)

    notice = Notification.objects.get(recipient=owner)
    assert notice.title == f"Steps of {process.name} are ready to publish"
    task = Task.objects.get(source_object_id=str(revision.pk))
    assert (task.assignee, task.status) == (owner, TaskStatus.TODO)
    with pytest.raises(ValidationError):
        bpm.request_publication(owner, revision)  # the owner publishes it

    with django_capture_on_commit_callbacks(execute=True):
        bpm.publish(owner, revision, version=revision.version)
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE


def test_a_later_publication_deploys_again_without_project_use(actors, process):
    owner, _author = actors
    first = saved(owner, bpm.steps_draft(owner, process), step("", "Receive"))
    first = bpm.publish(owner, first, version=first.version)
    m.ProcessDeployment.objects.filter(revision=first).update(project_use=True)

    draft = bpm.steps_draft(owner, process)
    assert (draft.cycle.light, draft.cycle.baseline, draft.parent) == (True, first, first)
    code = bpm_steps.steps_from_xml(draft.xml)[0][0]["code"]
    second = saved(owner, draft, step(code, "Receive"), step("", "Decide", code))
    second = bpm.publish(owner, second, version=second.version)

    assert second.deployment.is_live and not first.deployment.is_live
    assert second.deployment.project_use is False
    assert m.ChangeAssessment.objects.filter(owner_authorized_process=process).count() == 2


def test_a_simplified_edit_goes_through_review_without_analysis_or_referrals(actors, process):
    owner, reviewer = actors
    revision = saved(owner, bpm.steps_draft(owner, process), step("", "Receive"))

    approve(owner, reviewer, revision)
    cycle = m.ProcessCycle.objects.get(pk=revision.cycle_id)
    assert cycle.state == "IMPLEMENT"
    cycle = bpm.transition(owner, cycle, "adopt", evidence="Team trained", version=cycle.version)
    # Nothing to measure: the simplified edit closes after its adoption too.
    assert cycle.state == "CLOSED" and bpm.latest_baseline(process) == revision


def test_publish_refuses_a_model_saved_since_it_was_read(actors, process):
    owner, author = actors
    revision = saved(owner, bpm.steps_draft(owner, process), step("", "Receive"))
    read = revision.version
    saved(author, revision, step("", "Receive"), step("", "Decide", "Step_1"))

    with pytest.raises(ValidationError, match="Reload the model before this decision."):
        bpm.publish(owner, revision, version=read)
    assert m.ProcessModelRevision.objects.get(pk=revision.pk).state == "DRAFT"


def test_owner_publication_cannot_skip_full_cycle_implementation(actors, process):
    owner, _ = actors
    cycle = start(owner, planned(process))
    revision = cycle.revisions.get(purpose="TO_BE")
    revision = bpm.save_steps(
        owner,
        revision,
        steps=[step("", "Receive")],
        responsibilities=[],
        version=revision.version,
        convert=True,
    )
    with pytest.raises(ValidationError, match="required implementation item"):
        bpm.publish(owner, revision, version=revision.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT" and not m.ProcessDeployment.objects.filter(revision=revision).exists()


def test_owner_publication_checks_task_pools_before_deploying(actors, process):
    from core.models import AccessRole, Capability

    owner, _ = actors
    role = AccessRole.objects.create(code="PROCESS_POOL", name="Process pool")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["management.tasks.read", "management.tasks.execute"])
    )
    revision = saved(owner, bpm.steps_draft(owner, process), step("", "Review", performer=f"role:{role.id}"))
    with pytest.raises(ValidationError, match="Open the task pool"):
        bpm.publish(owner, revision, version=revision.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT" and not m.ProcessDeployment.objects.filter(revision=revision).exists()
    from work.models import TaskPoolPolicy

    TaskPoolPolicy.objects.create(
        unit=process.unit, required_role=role, self_claim_enabled=True, configured_by=owner
    )
    assert bpm.publish(owner, revision, version=revision.version).state == "APPROVED"
