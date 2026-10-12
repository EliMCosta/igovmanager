from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import CapabilityCode, Notification, NotificationSeverity, Role
from core.permissions import action_capability_candidates
from core.review import notify
from governance.models import Application, ChangeAssessment, ChangeStatus, ReferenceValueKind
from governance.services.grc_work import finish_task, pending_task
from governance.services.oversight import (
    assess_change,
    close_change,
    decide_change,
    reassign_change,
    return_change,
)
from governance.services.releases import create_version
from tests.support import releases as release_fixtures
from tests.support.governance_oversight import reference

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup

pytestmark = pytest.mark.django_db


def _change(unit, owner, code):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference=code,
        title=f"Change {code}",
        description="Certificate rotation.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
    )
    change.target_nodes.add(
        Application.objects.create(name=f"Bus {code}", description="Bus", unit=unit).topology_node
    )
    return change


def _request(recipient, about):
    """The notice a recipient got to act on ``about``."""
    return Notification.objects.get(recipient=recipient, about=_label(about))


def _label(record):
    return f"{record._meta.label_lower}:{record.pk}"


def test_request_settles_when_its_task_closes(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change, other = _change(unit, owner, "CHG-A"), _change(unit, owner, "CHG-B")
    assess_change(change, owner, decider)
    assess_change(other, owner, decider)

    asked = _request(decider, change)
    # A request to act, not an item of information.
    assert asked.severity == NotificationSeverity.ACTION
    assert asked.read_at is None and _request(decider, other).read_at is None

    decide_change(change, decider, approve=True, notes="Risk accepted by the committee.")

    asked.refresh_from_db()
    assert asked.read_at is not None
    # The decision on one change leaves the request about the other one waiting.
    assert _request(decider, other).read_at is None


def test_everyone_who_shared_the_task_is_answered_when_it_closes(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-S")
    assess_change(change, owner, decider)
    # The owner follows the decision, with a request of their own about the same change.
    notify(owner, key=f"shared:{change.pk}", title="Prepare", message="Prepare", link="/", about=change)
    assert _request(decider, change).read_at is None and _request(owner, change).read_at is None

    # Nobody has anything left to do on a cancelled change.
    close_change(change, owner, outcome=ChangeStatus.CANCELLED, notes="Scope cancelled before approval.")

    assert _request(decider, change).read_at is not None
    assert _request(owner, change).read_at is not None


def test_a_return_stays_a_warning_and_settles_once_the_correction_is_resent(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-R")
    assess_change(change, owner, decider)
    return_change(change, decider, reason="Add the rollback plan.")

    returned = _request(owner, change)
    assert returned.severity == NotificationSeverity.WARNING and returned.read_at is None

    change.refresh_from_db()
    assess_change(change, owner, decider)

    returned.refresh_from_db()
    assert returned.read_at is not None


def test_reassignment_settles_only_the_previous_assignees_request(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    administrator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-M")
    assess_change(change, owner, first)
    assert _request(first, change).read_at is None

    reassign_change(change, administrator, second, reason="The first reviewer is away.")

    assert _request(first, change).read_at is not None
    # The new reviewer's own request is still waiting for them.
    assert _request(second, change).read_at is None
    assert _request(second, change).severity == NotificationSeverity.ACTION


def test_a_pool_task_settles_the_request_of_every_recipient(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-P")
    pending_task(
        change,
        required_capability=action_capability_candidates(CapabilityCode.CHANGES_REVIEW, "approve")[0],
        title="Decide the change",
        url="/manage/tasks/",
        unit_id=unit.pk,
    )
    for person in (first, second):
        notify(
            person,
            key=f"pool:{change.pk}:{person.pk}",
            title="Decide",
            message="Decide",
            link="/",
            about=change,
        )

    finish_task(change)

    assert _request(first, change).read_at is not None and _request(second, change).read_at is not None


def test_syncing_one_approver_keeps_the_requests_of_the_approver_who_still_holds_the_work(
    release_setup, user_factory, unit, django_capture_on_commit_callbacks
):
    from core.models import AccessRole, RoleAssignment
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    s = release_setup
    second = user_factory(role=None)
    RoleAssignment.objects.create(user=second, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    approvers = {s["reviewer"], second}
    with django_capture_on_commit_callbacks(execute=True):
        versions = [
            create_version(actor=s["actor"], target=s["service"].service, label=label)
            for label in ("3.0.0", "3.0.1")
        ]
    tasks = Task.objects.filter(source_object_id__in=[str(v.pk) for v in versions])
    assert tasks.count() == 2 and {t.assignee_id for t in tasks} <= {u.pk for u in approvers}
    holder = next(user for user in approvers if tasks.filter(assignee=user).exists())
    other = (approvers - {holder}).pop()
    asked = Notification.objects.filter(recipient=holder, about__in=[_label(v) for v in versions])
    assert asked.count() == 2 and not asked.exclude(read_at=None).exists()

    # Syncing only the other approver hands each task to them; the holder is still an approver.
    reconcile_responsibilities({other.pk})

    assert tasks.filter(assignee=other).count() == 2
    assert not asked.exclude(read_at=None).exists()


def test_resending_a_returned_revision_answers_the_return_notice(unit, user_factory):
    from governance.models import GuidingDocument
    from governance.services.guiding_documents import return_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "3")
    document = GuidingDocument.objects.create(code="POL-RESEND", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    return_revision(revision, reviewer, reason="Cite the legal basis.")
    returned = _request(author, revision)
    assert returned.severity == NotificationSeverity.WARNING and returned.read_at is None

    revision.refresh_from_db()
    submit_revision(revision, author, reviewer)

    returned.refresh_from_db()
    assert returned.read_at is not None
