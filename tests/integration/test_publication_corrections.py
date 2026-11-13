from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, CapabilityCode, Notification, Role, RoleAssignment
from core.permissions import action_capability_candidates
from governance.models import PublicationCorrectionRequest
from governance.services import publication_corrections as domain
from governance.services.publication import approve, prepare_draft, submit_for_review
from tests.support.publication_corrections import editorial_case as _fixture_editorial_case
from work.models import Task

editorial_case = _fixture_editorial_case

pytestmark = pytest.mark.django_db


def _request(case):
    editor, owner, _, _, publication = case
    return domain.request_correction(publication, editor, description="Correct service hours", assignee=owner)


def _task(item, key):
    return Task.objects.get(source_key=f"{item._meta.label_lower}:{item.pk}:{key}")


def test_editorial_handoff_complement_confirmation_and_history(editorial_case):
    editor, owner, _, source, publication = editorial_case
    item = _request(editorial_case)
    assert _task(item, "correct").assignee == owner
    assert (
        domain.request_correction(publication, editor, description="Double submit", assignee=owner).pk
        == item.pk
    )
    source.service_hours = "Weekdays 08–18"
    source.save()
    item = domain.transition_correction(item, owner, action="answer", text="Hours updated")
    assert item.state == "ANSWERED" and _task(item, "correct").status == "DONE"
    assert _task(item, "confirm").assignee == editor
    item = domain.transition_correction(item, editor, action="complement", text="Include holidays")
    assert item.state == "OPEN" and _task(item, "confirm").status == "DONE"
    assert _task(item, "correct").status == "TODO"
    item = domain.transition_correction(item, owner, action="answer", text="Holidays included")
    item = domain.transition_correction(item, editor, action="confirm")
    assert item.state == "CLOSED" and item.closed_at
    assert _task(item, "confirm").status == "DONE"
    events = AuditEvent.objects.filter(
        object_type=item._meta.label_lower,
        object_id=str(item.pk),
        action__startswith="WORKFLOW_EDITORIAL_CORRECTION_",
    )
    assert {event.metadata["message"] for event in events} >= {
        "Hours updated",
        "Include holidays",
        "Holidays included",
    }
    assert not Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}", read_at=None).exists()
    from core.management.commands.verify_audit import verify_chain

    assert verify_chain()["status"] == "ok"


def test_answered_request_is_read_only_for_the_custodian(client, editorial_case):
    _, owner, _, _, _ = editorial_case
    item = domain.transition_correction(
        _request(editorial_case), owner, action="answer", text="Source updated"
    )
    client.force_login(owner)
    page = client.get(reverse("management:publication-correction-detail", args=[item.pk]))
    assert page.status_code == 200
    assert not page.context["can_answer"]
    assert b'id="correction-response"' not in page.content


def test_source_and_editorial_permissions_stay_separate(client, editorial_case, user_factory):
    editor, owner, outsider, source, publication = editorial_case
    publication.title = "Private editorial draft title"
    publication.save()
    item = _request(editorial_case)
    assert owner in domain.eligible_correctors(publication)
    assert outsider not in domain.eligible_correctors(publication)
    assert editor not in domain.eligible_correctors(publication)
    task = _task(item, "correct")
    assert publication.title not in task.title
    client.force_login(owner)
    page = client.get(reverse("management:publication-correction-detail", args=[item.pk]))
    assert page.status_code == 200 and "Private editorial draft title" not in page.content.decode()
    assert page.context["source_url"] == reverse("management:service-detail", args=[source.pk])
    assert not page.context["can_manage_correction"]
    with pytest.raises(PermissionDenied):
        domain.transition_correction(item, owner, action="cancel", text="Not mine to cancel")
    with pytest.raises(PermissionDenied):
        domain.transition_correction(item, editor, action="answer", text="No source access")
    client.force_login(editor)
    page = client.get(reverse("management:publication-correction-detail", args=[item.pk]))
    assert not page.context["source_url"]
    client.force_login(outsider)
    assert client.get(reverse("management:publication-correction-detail", args=[item.pk])).status_code == 403
    with pytest.raises(ValidationError):
        domain.request_correction(publication, editor, description="Wrong scope", assignee=outsider)


def test_nonparticipant_reviewer_sees_no_inaccessible_correction_links(
    client, editorial_case, user_factory, unit
):
    item = _request(editorial_case)
    reviewer = user_factory(role=Role.PUBLISHER, unit=unit)
    client.force_login(reviewer)
    page = client.get(reverse("management:publication-detail", args=[item.publication_id]))
    assert page.status_code == 200
    detail = reverse("management:publication-correction-detail", args=[item.pk])
    assert detail not in page.content.decode()
    assert client.get(detail).status_code == 403


def test_permission_loss_and_reassignment_are_rechecked(editorial_case, user_factory, unit):
    editor, owner, _, _, _ = editorial_case
    item = _request(editorial_case)
    owner.is_active = False
    # Simulate an external identity revocation; normal deactivation first requires reassignment.
    type(owner).objects.filter(pk=owner.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        domain.transition_correction(item, owner, action="answer", text="Revoked")
    replacement = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    item = domain.transition_correction(
        item, editor, action="reassign", text="New responsible person", assignee=replacement
    )
    assert _task(item, "correct").assignee == replacement
    assert not Notification.objects.filter(
        recipient=owner, about=f"{item._meta.label_lower}:{item.pk}", read_at=None
    ).exists()
    item = domain.transition_correction(item, replacement, action="answer", text="Updated")
    domain.transition_correction(item, editor, action="cancel", text="Request superseded")
    assert _task(item, "confirm").status == "CANCELLED"


def test_validation_stale_posts_and_active_constraint(editorial_case):
    editor, owner, _, _, publication = editorial_case
    with pytest.raises(ValidationError):
        domain.request_correction(publication, editor, description=" ", assignee=owner)
    item = _request(editorial_case)
    version = item.updated_at.isoformat()
    for action in ("answer", "cancel", "reassign"):
        with pytest.raises(ValidationError):
            domain.transition_correction(item, owner if action == "answer" else editor, action=action)
    item = domain.transition_correction(item, owner, action="answer", text="Updated", version=version)
    with pytest.raises(ValidationError, match="changed"):
        domain.transition_correction(item, editor, action="confirm", version=version)
    with pytest.raises(IntegrityError), transaction.atomic():
        PublicationCorrectionRequest.objects.create(
            publication=publication, requested_by=editor, assignee=owner, description="Duplicate"
        )


def test_correction_does_not_publish_or_block_existing_review(editorial_case, user_factory, unit):
    editor, _, _, _, publication = editorial_case
    item = _request(editorial_case)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    item.refresh_from_db()
    assert snapshot.pk and item.state == "OPEN"


def test_task_cannot_be_completed_outside_editorial_flow(editorial_case):
    from work.adapters import source_transition_blocker

    _, owner, _, _, _ = editorial_case
    item = _request(editorial_case)
    assert source_transition_blocker(_task(item, "correct"), "DONE", owner)


def test_reconciliation_repairs_deleted_request_tasks_and_deduplicates_notices(editorial_case):
    item = _request(editorial_case)
    task = _task(item, "correct")
    count = Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}").count()
    domain.reconcile_corrections()
    domain.reconcile_corrections()
    assert Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}").count() == count
    item.delete()
    domain.reconcile_corrections()
    task.refresh_from_db()
    assert task.status == "CANCELLED"


def test_reconciliation_cancels_requests_for_deleted_sources(editorial_case):
    _, _, _, source, _ = editorial_case
    item = _request(editorial_case)
    source.delete()
    domain.reconcile_corrections()
    item.refresh_from_db()
    assert item.state == "CANCELLED" and item.closed_at
    assert _task(item, "correct").status == "CANCELLED"


def test_reconciliation_closes_stale_phase_tasks_even_when_current_participant_is_inactive(editorial_case):
    editor, owner, _, _, _ = editorial_case
    item = domain.transition_correction(_request(editorial_case), owner, action="answer", text="Updated")
    correct_task = _task(item, "correct")
    confirm_task = _task(item, "confirm")

    # Simulate drift leaving the answered request's prior correction task open while the editor is inactive.
    Task.objects.filter(pk=correct_task.pk).update(status="TODO", closed_at=None)
    type(editor).objects.filter(pk=editor.pk).update(is_active=False)
    domain.reconcile_corrections()
    correct_task.refresh_from_db()
    assert correct_task.status == "DONE" and correct_task.closed_at

    # Likewise, an open request's stale confirmation task is closed even when the custodian is inactive.
    PublicationCorrectionRequest.objects.filter(pk=item.pk).update(state="OPEN")
    type(owner).objects.filter(pk=owner.pk).update(is_active=False)
    domain.reconcile_corrections()
    confirm_task.refresh_from_db()
    assert confirm_task.status == "DONE" and confirm_task.closed_at


def test_cancel_with_inactive_custodian_preserves_assignment_and_settles_notices(client, editorial_case):
    from core.management.commands.verify_audit import verify_chain

    editor, owner, _, _, _ = editorial_case
    item = _request(editorial_case)
    task = _task(item, "correct")
    # External identity revocation can precede reassignment of the outstanding work.
    type(owner).objects.filter(pk=owner.pk).update(is_active=False)
    client.force_login(editor)
    response = client.post(
        reverse("management:publication-correction-detail", args=[item.pk]),
        {"action": "cancel", "text": "Source superseded", "version": item.updated_at.isoformat()},
    )
    assert response.status_code == 302
    item.refresh_from_db()
    task.refresh_from_db()
    assert item.state == "CANCELLED" and item.closed_at
    assert task.status == "CANCELLED" and task.closed_at
    assert task.assignee_id == owner.pk
    assert task.activities.filter(event_type="SOURCE_CLOSED").exists()
    assert not Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}", read_at=None).exists()
    assert verify_chain()["status"] == "ok"


@pytest.mark.parametrize("entrypoint", ["prepare", "edit"])
def test_editor_change_transfers_answered_confirmation(
    client, editorial_case, user_factory, unit, entrypoint
):
    editor, owner, _, source, publication = editorial_case
    item = domain.transition_correction(_request(editorial_case), owner, action="answer", text="Updated")
    task = _task(item, "confirm")
    replacement = user_factory(role=Role.EDITOR, unit=unit)
    if entrypoint == "prepare":
        publisher = user_factory(role=Role.PUBLISHER, unit=unit)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)
        publication = prepare_draft(source, replacement)
    else:
        coordinator = AccessRole.objects.create(code="EDITORIAL_COORDINATOR", name="Editorial coordinator")
        coordinator.capabilities.set(
            Capability.objects.filter(
                code__in={
                    *action_capability_candidates(CapabilityCode.PUBLICATIONS_REVIEW, "read"),
                    *action_capability_candidates(CapabilityCode.PUBLICATIONS_REVIEW, "reassign"),
                }
            )
        )
        RoleAssignment.objects.create(user=replacement, role=coordinator, unit=unit)
        client.force_login(replacement)
        response = client.post(
            reverse("management:publication-detail", args=[publication.pk]), {"title": "Updated by editor"}
        )
        assert response.status_code == 302
        publication.refresh_from_db()
    task.refresh_from_db()
    assert publication.updated_by_id == replacement.pk
    assert task.assignee_id == replacement.pk and task.status == "TODO"
    assert _task(item, "confirm").pk == task.pk
    assert task.activities.filter(event_type="SOURCE_REASSIGNED", actor=replacement).exists()
    assert not Notification.objects.filter(
        recipient=editor, about=f"{item._meta.label_lower}:{item.pk}", read_at=None
    ).exists()
    client.force_login(editor)
    previous = client.get(reverse("management:publication-correction-detail", args=[item.pk]))
    assert not previous.context["can_manage_correction"]
    client.force_login(replacement)
    inbox = client.get(reverse("management:task-list"))
    assert task.pk in {row.pk for row in inbox.context["page"]}
    with pytest.raises(PermissionDenied):
        domain.transition_correction(item, editor, action="confirm")
    item = domain.transition_correction(item, replacement, action="confirm")
    assert item.state == "CLOSED" and _task(item, "confirm").status == "DONE"


def test_corrector_picker_does_not_query_each_unrelated_reader(client, editorial_case, user_factory, unit):
    editor, owner, _, _, publication = editorial_case
    client.force_login(editor)
    counts = []
    for extra in (0, 100):
        for _ in range(extra):
            user_factory(role=Role.VIEWER, unit=unit)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(reverse("management:publication-correction-create", args=[publication.pk]))
        assert response.status_code == 200
        assert list(response.context["form"].fields["assignee"].queryset) == [owner]
        counts.append(len(queries))
    print(f"Corrector picker GET queries (3 / 103 active users): {counts}")
    assert counts[1] <= counts[0] + 5


@pytest.mark.parametrize(
    "kind",
    [
        "SERVICE",
        "PROCESS",
        "SUPPLIER",
        "CONTRACT",
        "PAGE",
        "GUIDING_DOCUMENT",
        "PLAN",
        "UNIT_PLAN",
        "SHARED_PLAN",
    ],
)
def test_corrector_prefilter_preserves_domain_permissions_for_every_source(
    editorial_case, user_factory, unit, other_unit, kind
):
    from django.contrib.auth import get_user_model

    from core.models import UserIdentity
    from core.people import people
    from governance.models import (
        Contract,
        GuidingDocument,
        InstitutionalPage,
        ITProcess,
        PlanningTeamMember,
        ReferenceValue,
        Supplier,
    )
    from governance.services.publication_sources import can_correct_source
    from tests.support.planning import _cycle

    role = AccessRole.objects.create(code="CORRECTION_SCOPE_TEST", name="Scoped source custodian")
    role.capabilities.set(Capability.objects.all())
    global_writer, unit_writer, outside_writer, technical = [user_factory(role=None) for _ in range(4)]
    for user, scope in (
        (global_writer, None),
        (unit_writer, unit),
        (outside_writer, other_unit),
        (technical, None),
    ):
        RoleAssignment.objects.create(user=user, role=role, unit=scope)
    UserIdentity.objects.filter(user=technical).update(technical_account=True)
    inactive = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    type(inactive).objects.filter(pk=inactive.pk).update(is_active=False)
    user_factory(role=Role.ADMIN)
    source = editorial_case[3]
    resource_type = kind
    if kind == "PROCESS":
        category, _ = ReferenceValue.objects.get_or_create(
            kind="PROCESS_CATEGORY", code="CORRECTION_TEST", defaults={"label": "Correction test"}
        )
        source = ITProcess.objects.create(
            code="CORRECTION_TEST",
            name="Source process",
            unit=unit,
            owner=global_writer,
            category=category,
            next_review=timezone.localdate(),
        )
    elif kind in {"SUPPLIER", "CONTRACT"}:
        supplier = Supplier.objects.create(legal_name="Correction source supplier")
        contract = Contract.objects.create(
            number="CORRECTION", supplier=supplier, unit=unit, object="Service"
        )
        source = supplier if kind == "SUPPLIER" else contract
    elif kind == "PAGE":
        source = InstitutionalPage.objects.create(
            title="Correction page", slug="correction-page", body="Body"
        )
    elif kind == "GUIDING_DOCUMENT":
        source = GuidingDocument.objects.create(
            code="CORRECTION_TEST", kind="POLICY", unit=unit, owner=global_writer
        )
    elif kind.endswith("PLAN"):
        approver = user_factory(role=Role.GOVERNANCE_MANAGER)
        units = (unit, other_unit) if kind == "SHARED_PLAN" else (unit,) if kind == "UNIT_PLAN" else ()
        cycle = _cycle(mode="CONSOLIDATED", manager=global_writer, approver=approver, units=units)
        for user in (unit_writer, outside_writer):
            PlanningTeamMember.objects.create(cycle=cycle, user=user, role="MEMBER")
        if kind == "SHARED_PLAN":
            RoleAssignment.objects.create(user=unit_writer, role=role, unit=other_unit)
        source, resource_type = cycle.plans.get(), "PLAN"
    publication = SimpleNamespace(resource_type=resource_type, resource_id=source.pk)
    expected = {
        user.pk
        for user in people(get_user_model().objects.filter(is_active=True))
        if can_correct_source(user, source)
    }
    assert global_writer.pk in expected
    assert {user.pk for user in domain.eligible_correctors(publication)} == expected


def test_confirmation_sync_does_not_repeat_unchanged_notifications(editorial_case):
    _, owner, _, _, publication = editorial_case
    item = domain.transition_correction(_request(editorial_case), owner, action="answer", text="Updated")
    before = Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}").count()
    task = _task(item, "confirm")
    domain.sync_confirmation_task(publication, actor=None)
    domain.sync_confirmation_task(publication, actor=None)
    assert Notification.objects.filter(about=f"{item._meta.label_lower}:{item.pk}").count() == before
    assert _task(item, "confirm").updated_at == task.updated_at


@pytest.mark.parametrize("kind", ["UNIT_PLAN", "SHARED_PLAN", "TACTICAL_PLAN", "INSTITUTIONAL_PLAN"])
def test_plan_correction_tasks_preserve_scope_and_are_accessible_to_their_assignees(
    client, user_factory, unit, other_unit, kind
):
    from governance.models import Publication
    from tests.support.planning import _cycle, _tactical_plan

    institutional = kind == "INSTITUTIONAL_PLAN"
    units = () if institutional else (unit, other_unit) if kind == "SHARED_PLAN" else (unit,)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None if institutional else unit)
    editor = user_factory(role=Role.EDITOR, unit=None if institutional else unit)
    if kind == "SHARED_PLAN":
        RoleAssignment.objects.create(user=owner, role_id=Role.GOVERNANCE_MANAGER, unit=other_unit)
        RoleAssignment.objects.create(user=editor, role_id=Role.EDITOR, unit=other_unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    cycle = _cycle(
        mode="SEPARATE" if kind == "TACTICAL_PLAN" else "CONSOLIDATED",
        manager=owner,
        approver=approver,
        units=units,
    )
    plan = _tactical_plan(cycle, unit) if kind == "TACTICAL_PLAN" else cycle.plans.get()
    publication = Publication.objects.create(
        resource_type="PLAN",
        resource_id=plan.pk,
        slug="plan-correction",
        title=str(plan),
        created_by=editor,
        updated_by=editor,
    )
    assert owner in domain.eligible_correctors(publication)
    item = domain.request_correction(publication, editor, description="Correct public plan", assignee=owner)
    expected_unit_ids = {plan.unit_id} if plan.unit_id else {covered.pk for covered in units} or {None}

    def assert_inbox_access(person, key):
        task = _task(item, key)
        assert task.unit_id in expected_unit_ids
        assert task.assignee_id == person.pk
        client.force_login(person)
        assert (
            client.get(reverse("management:publication-correction-detail", args=[item.pk])).status_code == 200
        )
        assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
        inbox = client.get(reverse("management:task-list"))
        assert task.pk in {row.pk for row in inbox.context["page"]}
        return task

    correction_task = assert_inbox_access(owner, "correct")
    for action in ("complement", "confirm"):
        item = domain.transition_correction(item, owner, action="answer", text="Plan corrected")
        confirmation_task = assert_inbox_access(editor, "confirm")
        assert confirmation_task.unit_id == correction_task.unit_id
        item = domain.transition_correction(item, editor, action=action, text="Include the missing section")
        if action == "complement":
            assert assert_inbox_access(owner, "correct").pk == correction_task.pk
        else:
            assert item.state == "CLOSED"
            assert _task(item, "correct").status == _task(item, "confirm").status == "DONE"
            assert _task(item, "confirm").pk == confirmation_task.pk

    outsider = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(outsider)
    for task in (correction_task, confirmation_task):
        assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 403


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_answer_and_editor_change_keep_current_confirmation(editorial_case, user_factory, unit):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent editorial hand-offs need PostgreSQL")
    editor, owner, _, source, publication = editorial_case
    item = _request(editorial_case)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    replacement = user_factory(role=Role.EDITOR, unit=unit)
    start = Barrier(2, timeout=15)

    def run(operation):
        close_old_connections()
        try:
            start.wait()
            if operation == "answer":
                domain.transition_correction(item, owner, action="answer", text="Updated")
            else:
                prepare_draft(source, replacement)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run, operation) for operation in ("answer", "prepare")]
        for future in futures:
            future.result(timeout=30)
    publication.refresh_from_db()
    item.refresh_from_db()
    assert publication.updated_by_id == replacement.pk
    assert item.state == "ANSWERED" and _task(item, "correct").status == "DONE"
    assert _task(item, "confirm").assignee_id == replacement.pk


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_requests_create_one_active_request_and_task(editorial_case):
    if connection.vendor != "postgresql":
        pytest.skip("Row locking needs PostgreSQL")

    def create():
        close_old_connections()
        try:
            return _request(editorial_case).pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(lambda _: create(), range(2)))
    assert ids[0] == ids[1]
    assert Task.objects.filter(source_type="governance.publicationcorrectionrequest").count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_editorial_migration_preserves_existing_records_and_identity_guards(editorial_case):
    if connection.vendor != "postgresql":
        pytest.skip("Migration preservation is checked on PostgreSQL")
    from django.db.migrations.executor import MigrationExecutor

    from governance.models import Publication

    _, _, _, source, publication = editorial_case

    def fingerprint():
        return (
            Publication.objects.values("id", "title", "state", "draft_payload").get(pk=publication.pk),
            type(source).objects.values("id", "name", "service_hours").get(pk=source.pk),
            list(AuditEvent.objects.order_by("id").values_list("id", "entry_hash")),
        )

    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    before = fingerprint()
    try:
        MigrationExecutor(connection).migrate([("governance", "0009_generic_risk_display_names")])
        assert fingerprint() == before
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert fingerprint() == before
    item = _request(editorial_case)
    from uuid import uuid4

    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PublicationCorrectionRequest.objects.filter(pk=item.pk).update(id=uuid4())
