import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from governance.models import ChangeAssessment, ReferenceValue
from governance.release_models import (
    DeploymentState,
    DeploymentTarget,
    Release,
    ReleaseEvent,
    ReleaseItem,
    ReleaseStage,
    StageItem,
)
from governance.services.releases import (
    accept_stage,
    approve_release,
    approve_version,
    confirm_baseline,
    create_version,
    impacted_nodes,
    readiness,
    stage_versions,
    start_execution,
)
from integrations.release_models import ReleaseExecution
from integrations.release_transport import dispatch_release, resolve_execution, signature
from tests.support.client import without_analysis
from tests.support.releases import callback as callback
from tests.support.releases import conflicting_stage as conflicting_stage
from tests.support.releases import dispatch as dispatch
from tests.support.releases import make_change as make_change
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from tests.support.releases import release_setup as _fixture_release_setup

release_actor = _fixture_release_actor

release_reviewer = _fixture_release_reviewer
_unplanned_release_setup = _fixture_release_setup


@pytest.fixture
def release_setup(_unplanned_release_setup):
    # Transport/result scenarios start with authorized work; gate failures are tested separately.
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(_unplanned_release_setup["release"])
    return _unplanned_release_setup


pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("status_code", [200, 202, 302, 500])
def test_dispatch_builds_signed_request_with_pinned_ip_and_original_sni(release_setup, status_code):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    operation = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        patch("core.outbound.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 443))]),
        patch(
            "httpx.HTTPTransport.handle_request",
            autospec=True,
            return_value=httpx.Response(status_code, headers={"Location": "https://other.example/"}),
        ) as transport,
    ):
        dispatch_release({"execution_id": str(operation.pk)})
        dispatch_release({"execution_id": str(operation.pk)})
        transport.assert_called_once()
    sent = transport.call_args.args[1]
    assert sent.method == "POST"
    assert str(sent.url) == "https://8.8.8.8/deploy"
    assert sent.headers["Host"] == "executor.example"
    assert sent.extensions["sni_hostname"] == "executor.example"
    assert sent.headers["Idempotency-Key"] == str(operation.pk)
    assert json.loads(sent.content) == operation.payload
    assert sent.headers["X-GovTIC-Signature"] == signature(
        s["executor"].secret, sent.content, sent.headers["X-GovTIC-Timestamp"]
    )
    operation.refresh_from_db()
    assert operation.state == ("RUNNING" if status_code in {200, 202} else "VERIFYING")


def test_reversing_completed_release_reopens_it_until_result(release_setup):
    from governance.services.releases import close_release

    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventory")
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Accepted")
    operation = start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
    s["release"].refresh_from_db()
    assert s["release"].state == "RUNNING"
    assert s["release"].completed_at is None
    with pytest.raises(ValidationError, match="results"):
        close_release(actor=s["actor"], release=s["release"], notes="Close")
    callback(dispatch(operation))
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"
    close_release(actor=s["actor"], release=s["release"], notes="Rollback confirmed and results accepted")
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"


@pytest.mark.parametrize("named_owner", [True, False])
def test_deployed_stage_gives_its_acceptance_owner_a_task(release_setup, named_owner):
    from core.models import Notification
    from work.models import Task

    s = release_setup
    # Without a named acceptance owner, the release owner accepts (accept_stage).
    acceptor = s["reviewer"] if named_owner else s["actor"]
    if named_owner:
        ReleaseStage.objects.filter(pk=s["stage"].pk).update(acceptance_owner=acceptor)
        s["stage"].refresh_from_db()
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))

    task = Task.objects.get(source_type="governance", source_object_id=str(s["stage"].pk))
    assert (task.assignee, task.status, task.kind) == (acceptor, "TODO", "REVIEW")
    assert task.source_snapshot["assignment_field"] == "acceptance_owner"
    notice = Notification.objects.get(recipient=acceptor, about=f"governance.releasestage:{s['stage'].pk}")
    assert notice.read_at is None

    accept_stage(actor=acceptor, stage=s["stage"], notes="Accepted")

    task.refresh_from_db()
    notice.refresh_from_db()
    assert task.status == "DONE"
    assert notice.read_at is not None


@pytest.mark.parametrize("stage_state", ["DEPLOYED", "ACCEPTED", "FAILED", "FAILED_ROLLBACK"])
def test_cancelled_rollback_preserves_stage_and_can_retry(release_setup, stage_state):
    from governance.services.releases import schedule_releases

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    deployment = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(
        deployment,
        status="FAILED" if stage_state == "FAILED" else "SUCCEEDED",
        failed=s["service"].target_key if stage_state == "FAILED" else None,
    )
    if stage_state in {"ACCEPTED", "FAILED_ROLLBACK"}:
        accept_stage(actor=s["actor"], stage=s["stage"], notes="Accepted")
    if stage_state == "FAILED_ROLLBACK":
        rollback = dispatch(
            start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
        )
        callback(rollback, status="FAILED", failed=s["service"].target_key)

    s["stage"].refresh_from_db()
    previous_state = s["stage"].state
    before = list(DeploymentState.objects.order_by("pk").values())
    rollback = start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
    s["executor"].enabled = False
    s["executor"].save()
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(202)) as post,
    ):
        dispatch_release({"execution_id": str(rollback.pk)})
        post.assert_not_called()
    rollback.refresh_from_db()
    s["stage"].refresh_from_db()
    assert rollback.state == "CANCELLED"
    assert s["stage"].state == previous_state
    assert list(DeploymentState.objects.order_by("pk").values()) == before

    s["executor"].enabled = True
    s["executor"].save()
    count = s["stage"].executions.count()
    schedule_releases()
    assert s["stage"].executions.count() == count
    retry = dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Try again")
    )
    callback(retry)
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"


def test_rollback_stages_in_reverse_order(release_setup):
    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventory")
    later = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Second stage",
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    for item in s["release"].items.all():
        StageItem.objects.create(stage=later, item=item)
    approve_release(actor=s["actor"], release=s["release"])
    for stage in (s["stage"], later):
        callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
        accept_stage(actor=s["actor"], stage=stage, notes="Accepted")

    with pytest.raises(ValidationError, match="later stages"):
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
    for stage in (later, s["stage"]):
        operation = dispatch(
            start_execution(actor=s["actor"], stage=stage, action="ROLLBACK", notes="Roll back")
        )
        assert operation.state == "RUNNING"
        callback(operation)
        stage.refresh_from_db()
        assert stage.state == "ROLLED_BACK"
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == state.available_id == s["old"].pk


@pytest.mark.parametrize("same_versions", [False, True])
def test_rollback_cannot_overwrite_a_later_release(release_setup, same_versions):
    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventory")
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Accepted")
    versions = [s["new"], s["service"]]
    if not same_versions:
        versions = [
            approve_version(
                actor=s["reviewer"],
                version=create_version(actor=s["actor"], target=version.target, label="3.0.0"),
            )
            for version in versions
        ]
    later_release = Release.objects.create(
        code="R2",
        title="Later release",
        unit=s["target"].unit,
        owner=s["actor"],
        justification="Improvement",
        acceptance_criteria="Test approved",
        communication="Notify users",
        deployment_plan="Deploy",
        rollback_plan="Restore previous version",
    )
    later = ReleaseStage.objects.create(
        release=later_release,
        position=1,
        title="Later stage",
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    for version in versions:
        StageItem.objects.create(
            stage=later, item=ReleaseItem.objects.create(release=later_release, version=version)
        )
    approve_release(actor=s["actor"], release=later_release)
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(later_release)
    callback(dispatch(start_execution(actor=s["actor"], stage=later)))
    accept_stage(actor=s["actor"], stage=later, notes="Accepted")

    with pytest.raises(ValidationError, match="subsequent deployment"):
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
    assert not s["stage"].executions.filter(action="ROLLBACK").exists()
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == state.available_id == versions[0].pk

    # Once the newer release is reverted, the older release can also be restored.
    for stage in (later, s["stage"]):
        operation = dispatch(
            start_execution(actor=s["actor"], stage=stage, action="ROLLBACK", notes="Roll back")
        )
        assert operation.state == "RUNNING"
        callback(operation)
    state.refresh_from_db()
    assert state.installed_id == state.available_id == s["old"].pk


def test_partial_failure_and_rollback_preserve_per_item_state(release_setup):
    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Initial state observed")
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(op, "FAILED", failed=s["service"].target_key)
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == s["new"].pk
    assert state.available_id == s["old"].pk
    reverse = dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Service failure")
    )
    callback(reverse)
    state.refresh_from_db()
    assert state.installed_id == state.available_id == s["old"].pk


def test_timeout_does_not_retry_or_assume_success(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch(
            "httpx.HTTPTransport.handle_request", autospec=True, side_effect=httpx.ReadTimeout("timeout")
        ) as post,
    ):
        dispatch_release({"execution_id": str(op.pk)})
        dispatch_release({"execution_id": str(op.pk)})
        assert post.call_count == 1
    op.refresh_from_db()
    assert op.state == "VERIFYING"
    assert not DeploymentState.objects.exists()
    with pytest.raises(ValidationError, match="pending"):
        start_execution(actor=s["actor"], stage=s["stage"])
    callback(op)
    op.refresh_from_db()
    assert op.state == "SUCCEEDED"


def test_callback_dedup_and_late_events(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(op, sequence=2)
    assert callback(op, sequence=2)["duplicate"]
    assert callback(op, sequence=1)["ignored"]
    with pytest.raises(ValidationError, match="new results"):
        callback(op, sequence=3)


def test_production_requires_change_and_prior_homologation(release_setup):
    s = release_setup
    prod = DeploymentTarget.objects.create(unit=s["target"].unit, environment="PRODUCTION")
    s["stage"].target = prod
    s["stage"].save()
    report = readiness(s["stage"])
    assert not report["ready"]
    assert any("approved change" in msg for msg in report["blockers"])
    assert any("Previous approval" in msg for msg in report["blockers"])


def test_unapproved_version_blocker_links_it_and_names_who_approves(release_setup):
    from django.urls import reverse

    s = release_setup
    # An approved version is immutable in PostgreSQL. Prepare a genuinely
    # unapproved replacement in the draft release instead of reverting approval.
    version = create_version(actor=s["actor"], target=s["new"].product, label="2.1.0", origin=s["new"])
    item = s["release"].items.get(version=s["new"])
    item.version = version
    item.save()
    report = readiness(s["stage"], viewer=s["actor"])
    issue = next(msg for msg in report["blockers"] if "awaiting approval" in msg)
    assert str(version) in issue and ("Ask:" in issue or "No one can approve" in issue)
    assert issue.url == reverse("management:release-record", args=["versions", version.pk])
    from governance.services.releases import notified_approvers, version_approvers, visible_versions

    # The names are exactly those handed the approval task: approvers who can read the version.
    named = {u.pk for u in notified_approvers(version)}
    assert named <= {u.pk for u in version_approvers(version)}
    assert all(visible_versions(u).filter(pk=version.pk).exists() for u in notified_approvers(version))


def _conflicting_change(s, title="Service change"):
    change = make_change(s, s["target"].unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(status="ASSESSED", title=title)
    change.refresh_from_db()
    return change


def test_readiness_lists_every_conflicting_stage_and_change(release_setup):
    s = release_setup
    other_stage_1 = conflicting_stage(s, code="R2", title="Conflicting stage 1")
    other_stage_2 = conflicting_stage(s, code="R3", title="Conflicting stage 2")
    change_1 = _conflicting_change(s, title="Conflicting change 1")
    change_2 = _conflicting_change(s, title="Conflicting change 2")

    report = readiness(s["stage"])
    stage_hits = [msg for msg in report["blockers"] if "another release stage" in msg]
    change_hits = [msg for msg in report["blockers"] if "with a change" in msg]
    assert len(stage_hits) == 2
    assert any(other_stage_1.title in msg for msg in stage_hits)
    assert any(other_stage_2.title in msg for msg in stage_hits)
    assert len(change_hits) == 2
    assert any(change_1.title in msg for msg in change_hits)
    assert any(change_2.title in msg for msg in change_hits)


def test_readiness_links_conflicts_only_for_readable_items(release_setup, user_factory):
    from django.urls import reverse

    s = release_setup
    other_stage = conflicting_stage(s)
    change = _conflicting_change(s)

    report = readiness(s["stage"], viewer=s["actor"])
    stage_issue = next(msg for msg in report["blockers"] if "another release stage" in msg)
    change_issue = next(msg for msg in report["blockers"] if "with a change" in msg)
    assert stage_issue.url == reverse("management:release-record", args=["stages", other_stage.pk])
    assert change_issue.url == reverse("management:change-detail", args=[change.pk])

    outsider = user_factory(role=None)
    report = readiness(s["stage"], viewer=outsider)
    stage_issue = next(msg for msg in report["blockers"] if "another release stage" in msg)
    change_issue = next(msg for msg in report["blockers"] if "with a change" in msg)
    assert stage_issue.url is None
    assert change_issue.url is None

    report = readiness(s["stage"])
    stage_issue = next(msg for msg in report["blockers"] if "another release stage" in msg)
    assert stage_issue.url is None


def stage_change_values(s):
    """The change form as posted from a release stage (change-create?stage=)."""
    reference = ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    return dict(
        title=s["stage"].title,
        description="Change planned from the stage",
        unit=str(s["stage"].unit_id),
        owner=s["actor"].pk,
        requester=s["actor"].pk,
        change_type=str(reference.pk),
        planned_start=s["stage"].planned_start.strftime("%Y-%m-%dT%H:%M"),
        planned_end=s["stage"].planned_end.strftime("%Y-%m-%dT%H:%M"),
        likelihood=1,
        operational_class="NORMAL",
        target_nodes=[str(pk) for pk in impacted_nodes(stage_versions(s["stage"]))],
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_change_from_stage_locks_the_task_graph_before_the_stage(client, release_setup):
    from django.urls import reverse

    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # The stage and the change are task sources: their saves take the graph lock, so it comes first.
    s = release_setup
    client.force_login(s["actor"])
    with advisory_lock_before_rows("governance_releasestage", GRAPH_LOCK):
        response = client.post(
            reverse("management:change-create") + f"?stage={s['stage'].pk}", stage_change_values(s)
        )
    assert response.status_code == 302
    s["stage"].refresh_from_db()
    assert s["stage"].change_id is not None


def test_create_change_from_stage_prefills_links_the_stage_and_is_authorized(
    client, release_setup, user_factory, other_unit
):
    from django.urls import reverse

    s = release_setup
    prod = DeploymentTarget.objects.create(unit=s["target"].unit, environment="PRODUCTION")
    s["stage"].target = prod
    s["stage"].save()
    url = reverse("management:change-create") + f"?stage={s['stage'].pk}"

    outsider = user_factory(role="GOVERNANCE_MANAGER", unit=other_unit)
    client.force_login(outsider)
    assert client.get(url).status_code == 403

    client.force_login(s["actor"])
    response = client.get(url)
    assert response.status_code == 200
    initial = response.context["form"].initial
    assert initial["title"] == s["stage"].title
    assert initial["unit"] == s["stage"].unit_id
    assert initial["planned_start"] == s["stage"].planned_start
    assert initial["planned_end"] == s["stage"].planned_end
    nodes = impacted_nodes(stage_versions(s["stage"]))
    assert set(initial["target_nodes"]) == nodes

    response = client.post(url, stage_change_values(s))
    if response.status_code != 302:
        assert response.status_code == 200, response.status_code
        pytest.fail(response.context["form"].errors)
    assert without_analysis(response.url) == reverse(
        "management:release-record", args=["releases", s["release"].pk]
    )
    s["stage"].refresh_from_db()
    assert s["stage"].change_id is not None
    assert s["stage"].change.title == s["stage"].title


def test_signed_callback_checks_signature_and_sequence(release_setup, client):
    import time

    from django.urls import reverse

    from integrations.release_transport import signature

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    body = json.dumps(
        {
            "schema_version": 1,
            "operation_id": str(op.pk),
            "event_id": "running-1",
            "sequence": 1,
            "status": "RUNNING",
        }
    ).encode()
    stamp = str(int(time.time()))
    url = reverse("release-callback", args=[op.pk])
    assert (
        client.post(url, body, content_type="application/json", HTTP_X_GOVTIC_TIMESTAMP=stamp).status_code
        == 401
    )
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GOVTIC_TIMESTAMP=stamp,
        HTTP_X_GOVTIC_SIGNATURE=signature(s["executor"].secret, body, stamp),
    )
    assert response.status_code == 202, response.content


def test_delivery_acceptance_and_date_changes_block_execution(release_setup):
    from governance.services.releases import accept_delivery
    from work.release_models import ReleaseDelivery, VersionProject
    from work.services import create_project

    s = release_setup
    project = create_project(
        actor=s["actor"],
        code="P2",
        title="Develop X 2",
        description="Improvement",
        manager=s["actor"],
        unit=s["target"].unit,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
    )
    task = project.tasks.get(structure_type="PACKAGE")
    contribution = VersionProject.objects.create(version=s["new"], project=project)
    delivery = ReleaseDelivery.objects.create(contribution=contribution, task=task)
    assert any("acceptance" in message for message in readiness(s["stage"])["blockers"])
    task.status = "DONE"
    task.due_date = timezone.localdate()
    task.save()
    accept_delivery(actor=s["actor"], delivery=delivery, notes="Staging evidence")
    approve_release(actor=s["actor"], release=s["release"])
    type(task).objects.filter(pk=task.pk).update(due_date=timezone.localdate() + timedelta(days=3))
    with pytest.raises(ValidationError):
        start_execution(actor=s["actor"], stage=s["stage"])


@pytest.mark.parametrize("audience", ["General", "Geral"])
def test_production_after_homologation_updates_catalog(release_setup, audience):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind

    s = release_setup
    stage = s["stage"]
    stage.planned_start = timezone.now() - timedelta(minutes=5)
    stage.planned_end = timezone.now() - timedelta(minutes=2)
    stage.save()
    target = DeploymentTarget.objects.create(
        unit=stage.target.unit, environment="PRODUCTION", audience=audience
    )
    change_type = ReferenceValue.objects.create(
        kind=ReferenceValueKind.CHANGE_TYPE, code="RELEASE_TEST_NORMAL", label="Normal"
    )
    change = ChangeAssessment.objects.create(
        title="New version",
        description="Deployment",
        unit=target.unit,
        owner=s["actor"],
        change_type=change_type,
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
        likelihood=1,
    )
    change.target_nodes.set([s["new"].target.topology_node, s["service"].target.topology_node])
    change.status = "APPROVED"
    change.save()
    assert change.external_reference.startswith("MUD-")
    production = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Production",
        target=target,
        executor=s["executor"],
        change=change,
        planned_start=change.planned_start,
        planned_end=change.planned_end,
    )
    for item in s["release"].items.all():
        StageItem.objects.create(stage=production, item=item)
    approve_release(actor=s["actor"], release=s["release"])
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(s["release"])
    plan_source_execution(change)
    # Run the already-approved homologation in its own window.
    with patch("django.utils.timezone.now", return_value=stage.planned_start + timedelta(seconds=30)):
        op = dispatch(start_execution(actor=s["actor"], stage=stage))
        callback(op)
        accept_stage(actor=s["actor"], stage=stage, notes="Staging completed")
    op = dispatch(start_execution(actor=s["actor"], stage=production))
    callback(op)
    accept_stage(actor=s["actor"], stage=production, notes="Production acceptance")
    assert (
        DeploymentState.objects.get(target_environment=target, product=s["new"].product).available_id
        == s["new"].pk
    )
    assert (
        s["service"].target.topology_node.outgoing_edges.filter(target=s["new"].target.topology_node).exists()
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_postgresql_concurrent_dispatch_and_callback(release_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection, connections

    if connection.vendor != "postgresql":
        pytest.skip("Concurrency guarantee requires PostgreSQL")
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    barrier = Barrier(2)

    def execute():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return str(start_execution(actor=s["actor"], stage=s["stage"]).pk)
            except ValidationError:
                return "blocked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(), range(2)))
    assert results.count("blocked") == 1
    assert ReleaseExecution.objects.filter(stage=s["stage"]).count() == 1
    op = dispatch(ReleaseExecution.objects.get(stage=s["stage"]))
    barrier = Barrier(2)

    def complete():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return callback(op)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: complete(), range(2)))
    assert sum(bool(value.get("duplicate")) for value in results) == 1
    assert op.callbacks.count() == 1


def stall_dispatch(operation):
    """Drive dispatch into VERIFYING, as a lost executor callback would."""
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, side_effect=httpx.ReadTimeout("timeout")),
    ):
        dispatch_release({"execution_id": str(operation.pk)})
    operation.refresh_from_db()
    return operation


def test_operator_resolves_stuck_deploy_execution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    assert op.state == "VERIFYING"

    resolve_execution(
        actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Confirmed at destination"
    )

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op.state == "SUCCEEDED"
    assert s["stage"].state == "DEPLOYED"
    deployment = DeploymentState.objects.get(target_environment=s["target"], **s["new"].target_values())
    assert deployment.confirmed_by_id == s["actor"].pk
    assert deployment.confirmation_notes == "Confirmed at destination"
    assert ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="DEPLOYED", actor=s["actor"]
    ).exists()


def test_operator_resolves_stuck_deploy_execution_as_failed(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))

    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="No response from executor")

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op.state == "FAILED"
    assert s["stage"].state == "FAILED"


def test_resolve_execution_requires_notes(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    with pytest.raises(ValidationError):
        resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="   ")
    op.refresh_from_db()
    assert op.state == "VERIFYING"


def test_resolve_execution_rejects_stage_without_verifying_execution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    with pytest.raises(ValidationError):
        resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Confirmed")


def test_resolve_execution_requires_dispatch_permission(release_setup, user_factory):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    unprivileged = user_factory()
    with pytest.raises(PermissionDenied):
        resolve_execution(actor=unprivileged, stage=s["stage"], status="SUCCEEDED", notes="Confirmed")
    op.refresh_from_db()
    assert op.state == "VERIFYING"


def test_operator_resolves_stuck_activation_and_failure_restores_previous_state(release_setup):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    s["stage"].activation_required = True
    s["stage"].save()
    approve_release(actor=s["actor"], release=s["release"])
    deploy = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(deploy)
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Functional tests passed")

    activation = stall_dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Make available")
    )
    assert activation.state == "VERIFYING"

    resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Availability confirmed")
    activation.refresh_from_db()
    s["stage"].refresh_from_db()
    assert activation.state == "SUCCEEDED"
    assert s["stage"].state == "ACCEPTED"
    assert ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="ACCEPTED", actor=s["actor"]
    ).exists()
    # The activation completes the release the same way an accepted stage does: event included.
    s["release"].refresh_from_db()
    assert s["release"].state == "COMPLETED"
    assert ReleaseEvent.objects.filter(release=s["release"], action="COMPLETED").count() == 1

    deactivation = stall_dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="DEACTIVATE", notes="Take down")
    )
    assert deactivation.state == "VERIFYING"

    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="Confirmation failed")
    deactivation.refresh_from_db()
    s["stage"].refresh_from_db()
    assert deactivation.state == "FAILED"
    # R2: the stage is restored to what it was before this activation attempt, not hard-FAILED.
    assert s["stage"].state == "ACCEPTED"
    restore_event = ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="ACCEPTED", actor=s["actor"]
    ).latest("created_at")
    assert "restored" in restore_event.notes


def test_late_executor_callback_rejected_after_operator_resolution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="No response from executor")
    op.refresh_from_db()
    assert op.state == "FAILED"

    # The operator's synthetic callback consumed last_sequence + 1; a late executor
    # callback with a lower/equal sequence is silently ignored...
    assert callback(op, sequence=op.last_sequence)["ignored"]
    # ...but one with a higher sequence hits "operation does not accept new results" (409 at the view).
    with pytest.raises(ValidationError, match="new results"):
        callback(op, sequence=op.last_sequence + 1)


def make_manual(s):
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()


def test_manual_deploy_awaits_confirmation_without_callback_url_or_job(release_setup, settings):
    from core.models import BackgroundJob

    s = release_setup
    settings.RELEASE_CALLBACK_BASE_URL = ""
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])

    op = start_execution(actor=s["actor"], stage=s["stage"])

    s["stage"].refresh_from_db()
    assert (op.state, s["stage"].state) == ("VERIFYING", "VERIFYING")
    assert op.dispatched_at and s["stage"].actual_start
    assert op.payload["callback_url"] == ""
    assert not BackgroundJob.objects.filter(job_type="release.dispatch").exists()


def test_manual_execution_refuses_callbacks_and_artifact_downloads_signed_with_the_empty_secret(
    release_setup, client
):
    import hashlib
    import hmac
    import time

    from django.urls import reverse

    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    body = json.dumps(
        {
            "schema_version": 1,
            "operation_id": str(op.pk),
            "event_id": "forged-1",
            "sequence": 1,
            "status": "SUCCEEDED",
            "items": [
                {"item_key": i["item_key"], "version_id": i["version_id"], "status": "SUCCEEDED"}
                for i in op.payload["items"]
            ],
        }
    ).encode()
    stamp = str(int(time.time()))

    def forged(message):
        return "sha256=" + hmac.new(b"", stamp.encode() + b"." + message, hashlib.sha256).hexdigest()

    callback = client.post(
        reverse("release-callback", args=[op.pk]),
        body,
        content_type="application/json",
        HTTP_X_GOVTIC_TIMESTAMP=stamp,
        HTTP_X_GOVTIC_SIGNATURE=forged(body),
    )
    artifact_url = reverse("release-artifact", args=[op.pk, op.payload["items"][0]["version_id"]])
    artifact = client.get(
        artifact_url, HTTP_X_GOVTIC_TIMESTAMP=stamp, HTTP_X_GOVTIC_SIGNATURE=forged(artifact_url.encode())
    )
    op.refresh_from_db()
    assert (callback.status_code, artifact.status_code, op.state) == (404, 404, "VERIFYING")
    with pytest.raises(ValueError):
        signature("", body, stamp)


def test_manual_confirmation_records_who_when_and_the_deployment(release_setup):
    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    with pytest.raises(ValidationError):
        resolve_execution(
            actor=s["actor"],
            stage=s["stage"],
            status="SUCCEEDED",
            notes="Deployed",
            performed_by="Night shift",
            performed_at=timezone.now() + timedelta(minutes=5),
        )
    performed_at = timezone.now()

    resolve_execution(
        actor=s["actor"],
        stage=s["stage"],
        status="SUCCEEDED",
        notes="Deployed by the night shift",
        performed_by="Night shift",
        performed_at=performed_at,
    )

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert (op.state, s["stage"].state) == ("SUCCEEDED", "DEPLOYED")
    assert s["stage"].actual_end == performed_at
    assert op.result["performed"] == {"by": "Night shift", "at": performed_at.isoformat()}
    deployment = DeploymentState.objects.get(target_environment=s["target"], **s["new"].target_values())
    assert deployment.installed_id == s["new"].pk


def test_manual_confirmation_requires_performer_and_date_after_dispatch(release_setup):
    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    base = {"actor": s["actor"], "stage": s["stage"], "status": "SUCCEEDED", "notes": "Deployed"}
    with pytest.raises(ValidationError):
        resolve_execution(**base)
    with pytest.raises(ValidationError):
        resolve_execution(
            **base, performed_by="Night shift", performed_at=op.dispatched_at - timedelta(minutes=1)
        )
    resolve_execution(
        **base, performed_by="Night shift", performed_at=timezone.localtime().replace(tzinfo=None)
    )
    op.refresh_from_db()
    assert op.state == "SUCCEEDED"


def test_manual_rollback_restores_the_previous_availability(release_setup):
    s = release_setup
    make_manual(s)
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventory")
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    resolve_execution(
        actor=s["actor"],
        stage=s["stage"],
        status="SUCCEEDED",
        notes="Deployed",
        performed_by="Ops",
        performed_at=timezone.now(),
    )
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Accepted")

    rollback = start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Roll back")
    assert rollback.state == "VERIFYING"
    resolve_execution(
        actor=s["actor"],
        stage=s["stage"],
        status="SUCCEEDED",
        notes="Restored by hand",
        performed_by="Ops",
        performed_at=timezone.now(),
    )

    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == state.available_id == s["old"].pk


def test_manual_execution_keeps_the_execution_permission(release_setup, user_factory):
    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    outsider = user_factory()
    with pytest.raises(PermissionDenied):
        start_execution(actor=outsider, stage=s["stage"])
    start_execution(actor=s["actor"], stage=s["stage"])
    with pytest.raises(PermissionDenied):
        resolve_execution(actor=outsider, stage=s["stage"], status="SUCCEEDED", notes="Deployed")


def test_scheduler_leaves_manual_stages_to_people(release_setup):
    from governance.services.releases import schedule_releases
    from tests.support.planning_helpers import plan_source_execution

    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    plan_source_execution(s["release"])

    schedule_releases()

    s["stage"].refresh_from_db()
    assert s["stage"].state == "PLANNED"
    assert not s["stage"].executions.exists()


@pytest.mark.parametrize("boundary", ["start", "end"])
def test_manual_confirmation_preserves_window_boundaries_and_seconds(release_setup, monkeypatch, boundary):
    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    # An outside deployment may have been dispatched before the authorized window opened.
    s["stage"].executions.filter(pk=op.pk).update(dispatched_at=s["stage"].planned_start)
    instant = s["stage"].planned_start if boundary == "start" else s["stage"].planned_end
    monkeypatch.setattr(
        "integrations.release_transport.timezone.now", lambda: s["stage"].planned_end + timedelta(seconds=1)
    )
    resolve_execution(
        actor=s["actor"],
        stage=s["stage"],
        status="SUCCEEDED",
        notes="Exact window boundary",
        performed_by="Ops",
        performed_at=instant,
    )
    s["stage"].refresh_from_db()
    assert s["stage"].actual_end == instant
    assert s["stage"].executions.get(pk=op.pk).result["performed"]["at"] == instant.isoformat()


def test_manual_confirmation_rejects_an_instant_after_the_window(release_setup, monkeypatch):
    s = release_setup
    make_manual(s)
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    monkeypatch.setattr(
        "integrations.release_transport.timezone.now", lambda: s["stage"].planned_end + timedelta(minutes=1)
    )
    with pytest.raises(ValidationError):
        resolve_execution(
            actor=s["actor"],
            stage=s["stage"],
            status="SUCCEEDED",
            notes="Too late",
            performed_by="Ops",
            performed_at=s["stage"].planned_end + timedelta(microseconds=1),
        )
    s["stage"].refresh_from_db()
    assert s["stage"].state == "VERIFYING"


def test_start_activation_includes_guiding_revision_sha256(release_setup, unit, user_factory):
    import hashlib

    from django.core.files.uploadedfile import SimpleUploadedFile

    from core.models import Role
    from governance.models import GuidingDocument, GuidingDocumentSourceKind, GuidingDocumentVisibility
    from governance.services.guiding_documents import approve_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision, _passive_pdf_bytes

    s = release_setup
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(
        code="GD-ACT", kind="POLICY", unit=unit, owner=author, visibility=GuidingDocumentVisibility.INTERNAL
    )
    control_release, control = _catalog(author)
    revision = _draft_revision(document, control_release, control, author)
    pdf_bytes = _passive_pdf_bytes()
    revision.source_kind = GuidingDocumentSourceKind.FILE
    revision.url = ""
    revision.mime_type = "application/pdf"
    revision.file = SimpleUploadedFile("policy.pdf", pdf_bytes, content_type="application/pdf")
    revision.size = len(pdf_bytes)
    revision.source_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    revision.save()
    submit_revision(revision, author, approver)
    revision = approve_revision(revision, approver)

    gd_version = create_version(
        actor=s["actor"],
        target=document,
        label=revision.semver,
        guiding_revision=revision,
    )
    approve_version(actor=s["reviewer"], version=gd_version)

    release = Release.objects.create(
        code="R-GD",
        title="Guiding doc release",
        unit=unit,
        owner=s["actor"],
        justification="J",
        acceptance_criteria="A",
        communication="C",
        deployment_plan="D",
        rollback_plan="R",
    )
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Activation",
        target=s["target"],
        executor=s["executor"],
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
        activation_required=True,
        acceptance_owner=s["reviewer"],
    )
    StageItem.objects.create(
        stage=stage, item=ReleaseItem.objects.create(release=release, version=gd_version)
    )
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(release)
    approve_release(actor=s["actor"], release=release)
    callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
    accept_stage(actor=s["reviewer"], stage=stage, notes="Functionally accepted")

    activation = start_execution(actor=s["actor"], stage=stage, action="ACTIVATE", notes="Activate GD")
    assert activation.payload["items"] == [
        {
            "item_key": gd_version.target_key,
            "version_id": str(gd_version.pk),
            "sha256": revision.source_sha256,
        }
    ]
    assert revision.source_sha256 != ""
