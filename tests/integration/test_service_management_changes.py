import hashlib
import json
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.forms import person_label
from core.models import Notification, Role, RoleAssignment
from governance.models import ChangeAssessment, ChangeStatus, ReferenceValue, TopologyNode
from governance.release_models import DeploymentState, ReleaseStage
from governance.service_management_models import ChangePolicy, ChangeReview, ServiceImprovement
from governance.services import service_management as services
from governance.services.oversight import assess_change, close_change, decide_change
from governance.services.releases import accept_stage, approve_release, start_execution
from integrations.models import GLPIConnection
from integrations.operations import import_record
from integrations.release_transport import apply_callback
from tests.support import grc_integration as grc_fixtures
from tests.support import releases as release_fixtures
from tests.support.client import without_analysis, without_analysis_html
from tests.support.frontend import has_control
from tests.support.planning_helpers import plan_source_execution

catalog_factory = grc_fixtures.catalog_factory
local_baseline = grc_fixtures.local_baseline

dispatch = release_fixtures.dispatch
release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
_unplanned_release_setup = release_fixtures.release_setup


@pytest.fixture
def release_setup(_unplanned_release_setup):
    # The change's own authorization gate remains independent of this release's plan link.
    plan_source_execution(_unplanned_release_setup["release"])
    return _unplanned_release_setup


pytestmark = pytest.mark.django_db


make_change = release_fixtures.make_change
make_policy = release_fixtures.make_policy


def result(operation, status="SUCCEEDED", event_id="done"):
    data = {
        "schema_version": operation.payload["schema_version"],
        "operation_id": str(operation.pk),
        "event_id": event_id,
        "sequence": 1,
        "status": status,
        "items": [
            {
                "item_key": i["item_key"],
                "version_id": i["version_id"],
                "status": status,
                "evidence": "Confirmed by target",
            }
            for i in operation.payload["items"]
        ],
    }
    return apply_callback(
        execution_id=operation.pk, data=data, digest=hashlib.sha256(json.dumps(data).encode()).hexdigest()
    )


def test_standard_policy_authorizes_only_eligible_occurrence(release_setup, unit):
    s = release_setup
    policy = make_policy(s, unit, mode="AUTOMATIC")
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup hash",
        test_evidence="Passing health check",
    )
    authorized = services.authorize_standard(actor=s["actor"], change=change)
    assert authorized.status == "APPROVED"
    assert authorized.authorization_snapshot["automatic"] is True
    assert services.authorization_blockers(authorized) == []
    another = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="Tests",
    )
    with pytest.raises(ValidationError):
        services.authorize_standard(actor=s["actor"], change=another)


def test_observation_mode_does_not_authorize(release_setup, unit):
    s = release_setup
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=make_policy(s, unit),
        precondition_evidence="Backup",
        test_evidence="Tests",
    )
    change = services.authorize_standard(actor=s["actor"], change=change)
    assert change.status == "ASSESSED"
    assert change.authorization_snapshot == {}


def test_policy_revocation_and_context_drift_block_execution(release_setup, unit):
    s = release_setup
    policy = make_policy(s, unit, mode="AUTOMATIC")
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="Tests",
    )
    change = services.authorize_standard(actor=s["actor"], change=change)
    change.likelihood = 5
    assert services.authorization_blockers(change)
    change.refresh_from_db()
    services.revoke_policy(actor=s["reviewer"], record=policy, notes="Suspend template")
    change.refresh_from_db()
    assert services.authorization_blockers(change)


def test_approval_requires_independent_authority(release_setup, unit):
    policy = make_policy(release_setup, unit)
    policy.preconditions = "Changed"
    with pytest.raises(ValidationError):
        policy.save()
    with pytest.raises(ValidationError):
        policy.allowed_nodes.clear()


def test_emergency_requires_review_deadline(release_setup, unit):
    s = release_setup
    change = make_change(s, unit, operational_class="EMERGENCY")
    change = assess_change(change, s["actor"], s["reviewer"])
    with pytest.raises(ValidationError):
        decide_change(change, s["reviewer"], approve=True, notes="Urgent")


def test_emergency_change_form_requires_reason_and_deadline_at_save(client, release_setup, unit):
    s = release_setup
    client.force_login(s["actor"])
    reference = ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    values = dict(
        title="Emergency fix",
        description="Restore the failed service",
        unit=str(unit.pk),
        owner=s["actor"].pk,
        requester=s["actor"].pk,
        change_type=str(reference.pk),
        planned_start=timezone.now().isoformat(),
        planned_end=(timezone.now() + timedelta(minutes=30)).isoformat(),
        likelihood=1,
        operational_class="EMERGENCY",
        target_nodes=[str(TopologyNode.objects.get(product=s["new"].product).pk)],
    )
    response = client.post(reverse("management:change-create"), values)
    assert response.status_code == 200
    assert "emergency_reason" in response.context["form"].errors
    assert "review_due" in response.context["form"].errors
    assert ChangeAssessment.objects.count() == 0


def test_emergency_change_api_requires_reason_and_deadline(client, release_setup, unit):
    s = release_setup
    change = make_change(s, unit)
    client.force_login(s["actor"])
    response = client.patch(
        f"/api/v1/management/changes/{change.pk}/",
        {"operational_class": "EMERGENCY"},
        content_type="application/json",
    )
    assert response.status_code == 400
    detail = response.json()["error"]["detail"]
    assert "emergency_reason" in detail
    assert "review_due" in detail
    change.refresh_from_db()
    assert change.operational_class == "NORMAL"


def test_external_activation_does_not_publish_on_functional_acceptance(release_setup):
    s = release_setup
    s["executor"].protocol_version = 2
    s["executor"].supports_activation = True
    s["executor"].save()
    s["stage"].activation_required = True
    s["stage"].acceptance_owner = s["reviewer"]
    s["stage"].save()
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    dispatch(op)
    result(op)
    accept_stage(actor=s["reviewer"], stage=s["stage"], notes="Functional tests passed")
    assert not DeploymentState.objects.filter(
        target_environment=s["target"], available__isnull=False
    ).exists()
    activation = start_execution(
        actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Make available"
    )
    dispatch(activation)
    result(activation)
    assert (
        DeploymentState.objects.filter(target_environment=s["target"], available__isnull=False).count() == 2
    )
    assert result(activation) == {"duplicate": True}


def test_deactivating_completed_release_reopens_it_for_reactivation(release_setup):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    s["stage"].activation_required, s["stage"].acceptance_owner = True, s["reviewer"]
    s["stage"].save()
    approve_release(actor=s["actor"], release=s["release"])

    def run(action="DEPLOY", status="SUCCEEDED"):
        op = start_execution(actor=s["actor"], stage=s["stage"], action=action, notes=action)
        dispatch(op)
        result(op, status=status)
        s["release"].refresh_from_db()
        s["stage"].refresh_from_db()

    run()
    accept_stage(actor=s["reviewer"], stage=s["stage"], notes="Accepted")
    run("ACTIVATE")
    assert s["release"].state == "COMPLETED"
    run("DEACTIVATE")
    assert (s["release"].state, s["release"].completed_at, s["stage"].state) == ("RUNNING", None, "DEPLOYED")
    run("ACTIVATE")
    assert (s["release"].state, s["stage"].state) == ("COMPLETED", "ACCEPTED")
    # R2: a failed activation restores the stage's previous state (ACCEPTED here) instead
    # of leaving it hard-FAILED; since the stage is unchanged, the release stays COMPLETED.
    accepted_at = s["stage"].accepted_at
    run("DEACTIVATE", status="FAILED")
    assert (s["release"].state, s["stage"].state) == ("COMPLETED", "ACCEPTED")
    assert s["stage"].accepted_at == accepted_at
    last_event = s["stage"].release.events.filter(stage=s["stage"]).order_by("-created_at").first()
    assert "restored" in last_event.notes


def test_activation_rechecks_acceptance_authority_at_dispatch(release_setup):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    s["stage"].activation_required, s["stage"].acceptance_owner = True, s["reviewer"]
    s["stage"].save()
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    dispatch(op)
    result(op)
    accept_stage(actor=s["reviewer"], stage=s["stage"], notes="Accepted")
    activation = start_execution(actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Activate")
    RoleAssignment.objects.filter(user=s["reviewer"]).delete()
    from integrations.release_transport import dispatch_release

    dispatch_release({"execution_id": str(activation.pk)})
    activation.refresh_from_db()
    assert activation.state == "CANCELLED"


def test_improvement_completion_requires_effectiveness_evidence(release_setup, unit):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=s["actor"],
        unit=unit,
        source_key="test",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    services.record_improvement_action(actor=s["actor"], record=item, notes="Tuned the service")
    with pytest.raises(ValidationError):
        services.verify_record(actor=s["actor"], record=item, notes="Done")
    item = services.verify_record(actor=s["reviewer"], record=item, notes="Still fails", effective=False)
    assert item.effective is False
    services.record_improvement_action(actor=s["actor"], record=item, notes="Added capacity")
    item = services.verify_record(
        actor=s["reviewer"], record=item, notes="Observation confirms restored service", effective=True
    )
    assert item.effective is True


def test_failed_change_review_notifies_eligible_independent_verifiers(release_setup, unit):
    s = release_setup
    change = make_change(s, unit)
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Approved scope")
    change = close_change(change, s["actor"], outcome=ChangeStatus.FAILED, notes="Rollback needed")
    review = ChangeReview.objects.get(change=change)
    notification = Notification.objects.get(dedup_key=f"service-change-review:{review.pk}:{s['reviewer'].pk}")
    assert notification.recipient_id == s["reviewer"].pk
    # The review owner is not their own independent verifier.
    assert not Notification.objects.filter(
        dedup_key=f"service-change-review:{review.pk}:{s['actor'].pk}"
    ).exists()


def test_schedule_reviews_reminds_once_per_overdue_milestone(release_setup, unit, monkeypatch):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=s["actor"],
        unit=unit,
        source_key="milestone-test",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    today = timezone.localdate()

    def key(milestone, due=today):
        return f"service-review:serviceimprovement:{item.pk}:overdue:{due}:{milestone}:{s['actor'].pk}"

    services.schedule_reviews()
    services.schedule_reviews()
    notification = Notification.objects.get(dedup_key=key(0))
    assert notification.link == reverse(
        "management:service-management-detail", args=["improvements", item.pk]
    )
    assert item.title in notification.title

    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=3))
    services.schedule_reviews()
    assert not Notification.objects.filter(dedup_key=key(7)).exists()

    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=7))
    services.schedule_reviews()
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=10))
    services.schedule_reviews()
    assert Notification.objects.filter(dedup_key=key(7)).count() == 1

    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=30))
    services.schedule_reviews()
    assert Notification.objects.filter(dedup_key=key(30)).count() == 1

    # A postponed due date that lapses again reminds again from milestone 0.
    postponed = today + timedelta(days=40)
    ServiceImprovement.objects.filter(pk=item.pk).update(due_date=postponed)
    monkeypatch.setattr(timezone, "localdate", lambda: postponed)
    services.schedule_reviews()
    assert Notification.objects.filter(dedup_key=key(0, postponed)).count() == 1


def test_schedule_reviews_links_each_kind_to_its_own_detail_page(release_setup, unit):
    s = release_setup
    today = timezone.localdate()
    policy = ChangePolicy.objects.create(
        title="Expired routine",
        unit=unit,
        owner=s["actor"],
        code="EXPIRED",
        revision=1,
        valid_from=timezone.now() - timedelta(days=40),
        valid_until=timezone.now() + timedelta(days=40),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=1,
        preconditions="Backup verified",
        test_plan="Health check",
        rollback_plan="Restore snapshot",
        review_due=today,
        approved_by=s["reviewer"],
        approved_at=timezone.now(),
    )
    change = make_change(s, unit)
    review = ChangeReview.objects.create(
        title="Post-change review",
        unit=unit,
        owner=s["actor"],
        change=change,
        due_date=today,
    )
    services.schedule_reviews()
    for model_name, record, kind in (
        ("changepolicy", policy, "policies"),
        ("changereview", review, "reviews"),
    ):
        notification = Notification.objects.get(
            dedup_key__startswith=f"service-review:{model_name}:{record.pk}:overdue:"
        )
        assert notification.link == reverse("management:service-management-detail", args=[kind, record.pk])
        assert record.title in notification.title


def test_standard_authorization_api_uses_execute_permission(client, release_setup, unit):
    s = release_setup
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=make_policy(s, unit, mode="AUTOMATIC"),
        precondition_evidence="Backup",
        test_evidence="Passed",
    )
    client.force_login(s["actor"])
    response = client.post(f"/api/v1/management/changes/{change.pk}/authorize-standard/")
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "APPROVED"


def test_glpi_writeback_recovers_confirmation_without_second_submission(release_setup, unit):
    from unittest.mock import MagicMock, patch

    from integrations.glpi import GLPIError
    from integrations.operational_models import OperationalUpdate
    from integrations.operations import refer_to_change, send_governance_update

    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Writeback",
        direction="BIDIRECTIONAL",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(connection, "Problem", {"id": 5, "name": "Problem", "status": 2})
    refer_to_change(actor=s["actor"], record=record, change=make_change(s, unit))
    item = OperationalUpdate.objects.get(record=record)
    remote = MagicMock()
    remote.list.return_value = []
    remote.create.side_effect = GLPIError("Remote response lost")
    with patch("integrations.glpi.LegacyGLPIClient", return_value=remote):
        with pytest.raises(GLPIError):
            send_governance_update(item.pk)
        with pytest.raises(GLPIError):
            send_governance_update(item.pk)
        assert remote.create.call_count == 1
        remote.list.return_value = [{"id": 71, "content": f"[GovTIC:{item.event_key}]"}]
        assert send_governance_update(item.pk) == {"state": "SENT"}
        assert remote.create.call_count == 1


def test_glpi_writeback_retries_send_after_failed_preflight_read(release_setup, unit):
    from unittest.mock import MagicMock, patch

    from integrations.glpi import GLPIError
    from integrations.operational_models import OperationalUpdate
    from integrations.operations import refer_to_change, send_governance_update

    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Writeback",
        direction="BIDIRECTIONAL",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(connection, "Problem", {"id": 5, "name": "Problem", "status": 2})
    refer_to_change(actor=s["actor"], record=record, change=make_change(s, unit))
    item = OperationalUpdate.objects.get(record=record)
    remote = MagicMock()
    remote.list.side_effect = GLPIError("Temporary read failure")
    remote.create.return_value = {"id": 72}
    with patch("integrations.glpi.LegacyGLPIClient", return_value=remote):
        with pytest.raises(GLPIError):
            send_governance_update(item.pk)
        item.refresh_from_db()
        assert item.state == "QUEUED"
        remote.list.side_effect, remote.list.return_value = None, []
        assert send_governance_update(item.pk) == {"state": "SENT"}
    assert remote.create.call_count == 1


@pytest.mark.postgres
def test_postgresql_policy_history_cannot_be_overwritten(release_setup, unit):
    from django.db import DatabaseError, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL")
    policy = make_policy(release_setup, unit)
    with pytest.raises(DatabaseError), transaction.atomic():
        ChangePolicy.objects.filter(pk=policy.pk).update(max_uses=99)
    with pytest.raises(DatabaseError), transaction.atomic():
        ChangePolicy.allowed_nodes.through.objects.filter(changepolicy=policy).delete()


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_postgresql_policy_usage_serializes_concurrent_authorizations(release_setup, unit):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL")
    s = release_setup
    policy = make_policy(s, unit, mode="AUTOMATIC")
    changes = [
        make_change(
            s,
            unit,
            operational_class="STANDARD",
            policy=policy,
            precondition_evidence="Backup",
            test_evidence="Passed",
        )
        for _ in range(2)
    ]
    changes[1].planned_start += timedelta(minutes=30)
    changes[1].planned_end += timedelta(minutes=30)
    changes[1].save()
    barrier = Barrier(2)

    def authorize(pk):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            services.authorize_standard(actor=s["actor"], change=ChangeAssessment.objects.get(pk=pk))
            return True
        except ValidationError:
            return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(authorize, [item.pk for item in changes]))
    assert sorted(results) == [False, True]
    assert policy.authorizations.count() == 1


def test_new_release_scope_invalidates_recorded_change_authorization(release_setup, unit):
    s = release_setup
    change = make_change(s, unit)
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Approved scope")
    assert services.authorization_blockers(change) == []
    s["stage"].change = change
    s["stage"].save()
    assert services.authorization_blockers(change)


def _approved_with_stage(s, unit):
    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].planned_start, s["stage"].planned_end = change.planned_start, change.planned_end
    s["stage"].save()
    change = assess_change(change, s["actor"], s["reviewer"])
    return decide_change(change, s["reviewer"], approve=True, notes="Approved scope")


def test_moving_the_stage_inside_the_change_window_keeps_the_authorization(release_setup, unit):
    from django.utils.translation import gettext

    from governance.services.releases import readiness

    s = release_setup
    change = _approved_with_stage(s, unit)
    stage = ReleaseStage.objects.get(pk=s["stage"].pk)
    stage.planned_start, stage.planned_end = timezone.now(), change.planned_end - timedelta(minutes=5)
    stage.save()
    assert services.authorization_blockers(change) == []
    outside = gettext("The change window does not cover the stage.")
    assert outside not in readiness(stage)["blockers"]
    stage.planned_end = change.planned_end + timedelta(minutes=5)
    stage.save()
    assert services.authorization_blockers(change) == []
    assert outside in readiness(stage)["blockers"]  # a TEST stage too, not only production


def test_a_scope_difference_it_cannot_name_still_invalidates_the_authorization(release_setup, unit):
    s = release_setup
    change = _approved_with_stage(s, unit)
    assert services.authorization_blockers(change) == []
    # A stage key the check does not know (a future context field, a legacy snapshot) is still a difference.
    snapshot = change.authorization_snapshot
    snapshot["context"]["stages"][0]["unmapped_key"] = "x"
    ChangeAssessment.objects.filter(pk=change.pk).update(authorization_snapshot=snapshot)
    change.refresh_from_db()
    [issue] = services.authorization_blockers(change)
    assert "The scope changed since the approval: details of the authorized scope." in issue


def test_scope_edit_of_a_stage_invalidates_the_authorization(release_setup, unit):
    s = release_setup
    change = _approved_with_stage(s, unit)
    s["stage"].required = False
    s["stage"].save()
    assert services.authorization_blockers(change)


def test_change_guides_stage_planning_and_its_reauthorization_names_the_added_stage(
    release_setup, unit, other_unit, client, user_factory
):
    s = release_setup
    draft = make_change(s, unit)
    client.force_login(s["actor"])
    [plan_first] = client.get(reverse("management:change-detail", args=[draft.pk])).context["next_action"][
        "pending"
    ]
    assert plan_first.startswith("Plan the release stages before submitting")
    assert plan_first.url == reverse("management:release-create", args=["stages"]) + f"?change={draft.pk}"
    stage_form = client.get(plan_first.url).context["form"]
    assert draft in stage_form.fields["change"].queryset  # the draft that sent here is offered

    change = _approved_with_stage(s, unit)
    added = gettext("Change %(change)s is approved: adding this stage changes its authorized scope")
    new_stage = reverse("management:release-create", args=["stages"]) + f"?change={change.pk}"
    assert added % {"change": change} in client.get(new_stage).context["form_warning"]
    ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Production push",
        target=s["target"],
        executor=s["executor"],
        planned_start=change.planned_start,
        planned_end=change.planned_end,
        change=change,
    )
    [issue] = services.authorization_blockers(change)
    assert "stage “Production push” added" in issue
    # The titles are the viewer's to read: the others see a dash.
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    [hidden] = services.authorization_blockers(change, outsider)
    assert "stage “—” added" in hidden and "Production push" not in hidden
    url = reverse("management:change-detail", args=[change.pk])
    assert f'<option value="{s["reviewer"].pk}" selected>' in client.get(url).content.decode()
    client.post(reverse("management:change-assess", args=[change.pk]), {"reviewer": s["reviewer"].pk})

    client.force_login(s["reviewer"])
    response = client.get(url)
    assert 'id="change-reauthorization"' in response.content.decode()
    # The list opens with what it is, as the continuity plan's review does.
    assert [str(item) for item in response.context["next_action"]["pending"]] == [
        "Changed since the last approval: stage “Production push” added"
    ]


def test_planning_stages_for_a_unit_without_release_links_to_creating_one(
    release_setup, unit, other_unit, client
):
    s = release_setup
    RoleAssignment.objects.create(user=s["actor"], role_id="RELEASE_TEST", unit=other_unit)
    client.force_login(s["actor"])
    stages = reverse("management:release-create", args=["stages"])

    from html import escape
    from urllib.parse import urlencode

    planned = f"{stages}?change={make_change(s, other_unit).pk}"
    page = client.get(planned).content.decode()
    hint = f"A stage belongs to a release of the change&#x27;s unit, and {other_unit} has none yet."
    new_release = (
        reverse("management:release-create", args=["releases"])
        + "?"
        + urlencode({"unit": other_unit.pk, "next": planned})
    )
    assert f'{hint} <a href="{escape(new_release)}">New release</a>' in page
    # A unit that has a release offers it without the hint.
    assert hint.split(",")[0] not in client.get(f"{stages}?change={make_change(s, unit).pk}").content.decode()


def test_stage_readiness_checks_the_window_and_completed_waits_for_the_mandatory_stages(
    release_setup, unit, client
):
    from core.localization import format_date

    s = release_setup
    change = _approved_with_stage(s, unit)
    start = timezone.now() + timedelta(minutes=10)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(planned_start=start)
    approve_release(actor=s["actor"], release=s["release"])
    client.force_login(s["actor"])

    stage_page = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    readiness = stage_page.context["readiness"]
    assert not readiness["ready"] and stage_page.context["window_closed"]
    assert (
        gettext("The window starts at %(start)s; run the stage from then on.") % {"start": format_date(start)}
        in readiness["blockers"]
    )
    # With the planning gate lifted (it takes precedence) and the window started, the stages disable
    # "Completed" themselves, not only the hint beside it.
    with patch("governance.management_views.changes._change_gate", return_value=None):
        change_page = client.get(reverse("management:change-detail", args=[change.pk]))
    assert change_page.context["stages_pending"] and not change_page.context["window_pending"]
    assert has_control(
        change_page.text,
        "Completed",
        tag="button",
        disabled=None,
        **{"aria-describedby": "change-stages-pending"},
    )

    # Once the stage has run, its panel says where it stands instead of listing prerequisites.
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(state="DEPLOYED", functional_accepted_at=None)
    stage_url = reverse("management:release-record", args=["stages", s["stage"].pk])
    stage = ReleaseStage.objects.get(pk=s["stage"].pk)
    waiting = gettext("Awaiting acceptance by %(person)s") % {
        "person": person_label(stage.acceptance_owner or stage.release.owner)
    }
    assert client.get(stage_url).context["readiness"]["status"] == waiting
    accepted_at = timezone.now()
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(
        state="ACCEPTED", accepted_by=s["actor"], accepted_at=accepted_at, functional_accepted_at=accepted_at
    )
    assert client.get(stage_url).context["readiness"]["status"] == gettext(
        "Accepted by %(person)s on %(date)s"
    ) % {"person": person_label(s["actor"]), "date": format_date(accepted_at)}


def test_stale_change_is_resubmitted_for_decision_without_a_return(release_setup, unit, client):
    s = release_setup
    change = _approved_with_stage(s, unit)
    client.force_login(s["actor"])
    url = reverse("management:change-detail", args=[change.pk])
    assert 'id="change-authorization-outdated"' not in client.get(url).content.decode()
    client.post(reverse("management:change-assess", args=[change.pk]), {"reviewer": s["reviewer"].pk})
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED  # a current authorization is not resubmitted

    s["stage"].activation_required = True
    s["stage"].save()
    assert 'id="change-authorization-outdated"' in client.get(url).content.decode()
    client.post(reverse("management:change-assess", args=[change.pk]), {"reviewer": s["reviewer"].pk})
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED
    assert change.returned_by is None and change.decision_by is None
    change = decide_change(change, s["reviewer"], approve=True, notes="Scope re-approved")
    assert services.authorization_blockers(change) == []


@pytest.mark.postgres
def test_postgresql_stale_change_resubmission_takes_the_release_lock_first(release_setup, unit):
    s = release_setup
    change = _approved_with_stage(s, unit)
    s["stage"].required = False
    s["stage"].save()
    assert assess_change(change, s["actor"], s["reviewer"]).status == ChangeStatus.ASSESSED


def test_stage_form_of_an_approved_change_says_what_keeps_the_authorization(release_setup, unit, client):
    from governance.services.releases import window

    s = release_setup
    change = _approved_with_stage(s, unit)
    client.force_login(s["actor"])
    for kind, pk in (("stages", s["stage"].pk), ("stage-items", s["stage"].stage_items.first().pk)):
        warning = client.get(reverse("management:release-edit", args=[kind, pk])).context["form_warning"]
        assert str(change) in warning and window(change.planned_start, change.planned_end)["start"] in warning


@pytest.mark.parametrize("legacy_url", [False, True])
def test_execution_evidence_is_collected_once_with_authorized_destination(
    release_setup, local_baseline, user_factory, client, django_assert_num_queries, legacy_url
):
    from compliance.services.workflow import start_campaign
    from core.models import Role
    from governance.service_management_models import CollectedExecutionEvidence, ExecutionEvidenceCollection
    from tests.support.procedure_helpers import prepare_procedures

    s = release_setup
    manager, baseline, _item = local_baseline
    grc_fixtures.activate(baseline, manager)
    prepare_procedures(baseline.program)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    campaign = start_campaign(
        program=baseline.program,
        name="Service evidence",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=7),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    RoleAssignment.objects.create(
        user=assessment.executor, role=s["actor"].role_assignments.first().role, unit=s["release"].unit
    )
    collection = ExecutionEvidenceCollection.objects.create(
        title="Deployment confirmation",
        unit=s["release"].unit,
        owner=assessment.executor,
        stage=s["stage"],
        test_execution=assessment.test_runs.first(),
    )
    approve_release(actor=s["actor"], release=s["release"])
    operation = start_execution(actor=s["actor"], stage=s["stage"])
    dispatch(operation)
    result(operation)
    stage_url = reverse("management:release-record", kwargs={"kind": "stages", "pk": s["stage"].pk})
    original_path = f"/management/releases/records/stages/{s['stage'].pk}/" if legacy_url else stage_url
    with patch("governance.services.service_management.reverse", return_value=original_path):
        first = services.collect_execution_evidence(collection.pk, operation.pk)
    assert services.collect_execution_evidence(collection.pk, operation.pk) == first
    item = CollectedExecutionEvidence.objects.get(collection=collection)
    evidence = json.loads(item.evidence.description)
    assert evidence["destination"]["id"] == str(s["target"].pk)
    assert evidence["result"]["status"] == "SUCCEEDED"

    artifact = item.evidence
    original = {field.attname: getattr(artifact, field.attname) for field in artifact._meta.concrete_fields}
    assert without_analysis(artifact.url).endswith(original_path)
    assert artifact.sha256 == hashlib.sha256(without_analysis(artifact.url).encode()).hexdigest()

    from compliance.permissions import scoped_evidence
    from compliance.services.evidence import create_evidence

    external = create_evidence(
        actor=assessment.executor,
        program=baseline.program,
        assessment=assessment,
        title="External reference",
        record_url="https://external.example/management/releases/records/stages/reference/",
    )
    visible = list(scoped_evidence(assessment.executor))
    with django_assert_num_queries(0):
        destinations = {row.pk: row.access_url for row in visible}
    assert destinations[artifact.pk] == stage_url
    assert destinations[external.pk] == without_analysis(external.url)

    client.force_login(assessment.executor)
    for url in (
        reverse("compliance:assessment-detail", args=[assessment.pk]),
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        reverse("compliance:evidence-list"),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert f'href="{stage_url}"' in without_analysis_html(response.content.decode())
        assert f'href="{without_analysis(artifact.url)}"' not in without_analysis_html(
            response.content.decode()
        )
        assert f'href="{without_analysis(external.url)}"' in without_analysis_html(response.content.decode())
    response = client.get(reverse("compliance-evidence-detail", args=[artifact.pk]))
    assert response.status_code == 200
    assert response.json()["access_url"] == stage_url
    assert response.json()["url"] == without_analysis(artifact.url)
    assert response.json()["sha256"] == artifact.sha256

    artifact.refresh_from_db()
    assert {field: getattr(artifact, field) for field in original} == original
    assert services.collect_execution_evidence(collection.pk, operation.pk) == first


def test_authorization_context_is_internal_and_incident_association_is_rechecked(client, release_setup, unit):
    from governance.serializers import ChangeAssessmentSerializer
    from integrations.operations import confirm_correlation

    s = release_setup
    change = make_change(s, unit)
    # The change overlaps the stage window, so it must govern the stage rather than conflict with it.
    s["stage"].change = change
    s["stage"].planned_start, s["stage"].planned_end = change.planned_start, change.planned_end
    s["stage"].save()
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Authorized")
    plan_source_execution(change)
    data = ChangeAssessmentSerializer(change).data
    assert "context" not in data["authorization_snapshot"]
    assert data["authorization_snapshot"]["digest"] == change.authorization_snapshot["digest"]
    approve_release(actor=s["actor"], release=s["release"])
    operation = start_execution(actor=s["actor"], stage=s["stage"])
    dispatch(operation)
    result(operation)
    connection = GLPIConnection.objects.create(
        name="Incident association",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(
        connection, "Ticket", {"id": 12, "type": 1, "status": 2, "date": timezone.now().isoformat()}
    )
    record.service, record.stage = s["service"].service, s["stage"]
    record.save()
    confirm_correlation(actor=s["actor"], record=record, notes="Confirmed after investigation")
    client.force_login(s["actor"])
    response = client.patch(
        f"/api/v1/management/service-management/operations/{record.pk}/",
        {"service": None},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    record.refresh_from_db()
    assert record.correlation_confirmed is False


def _stage_data(s, change, position, title):
    return {
        "release": s["release"].pk,
        "position": position,
        "title": title,
        "target": s["target"].pk,
        "executor": s["executor"].pk,
        "change": change.pk,
        "planned_start": timezone.localtime(change.planned_start).strftime("%Y-%m-%dT%H:%M"),
        "planned_end": timezone.localtime(change.planned_end).strftime("%Y-%m-%dT%H:%M"),
        "required": "on",
    }


def test_a_draft_change_plans_every_stage_before_its_one_decision(release_setup, unit, client):
    """R4-XCUT-01: "Add stage" stays on the draft, its stage form offers it and a new release, and
    the stages planned before submitting take one decision."""
    from html import escape, unescape
    from urllib.parse import urlencode

    from governance.release_models import Release

    s = release_setup
    draft = make_change(s, unit)
    release_values = {
        "unit": unit,
        "owner": s["actor"],
        "justification": "Improvement",
        "acceptance_criteria": "Test approved",
        "communication": "Notify users",
        "deployment_plan": "Deploy",
        "rollback_plan": "Restore previous version",
    }
    completed = Release.objects.create(
        code="R-OLD", title="Past release", state="COMPLETED", **release_values
    )
    client.force_login(s["actor"])
    change_url = reverse("management:change-detail", args=[draft.pk])
    add = reverse("management:release-create", args=["stages"]) + f"?change={draft.pk}"

    page = client.get(add)
    form = page.context["form"]
    assert draft in form.fields["change"].queryset and completed not in form.fields["release"].queryset
    assert f"{draft} (Draft)" in unescape(page.content.decode())
    assert page.context["cancel_url"] == change_url  # Cancel goes back to the change (R4-XCUT-08)
    new_release = (
        reverse("management:release-create", args=["releases"])
        + "?"
        + urlencode({"unit": unit.pk, "next": add})
    )
    assert f'<a href="{escape(new_release)}">New release</a>' in page.content.decode()
    # The new release comes back to the stage form, chosen.
    response = client.post(
        new_release,
        {**release_values, "unit": unit.pk, "owner": s["actor"].pk, "code": "R-NEW", "title": "New release"},
    )
    created = Release.objects.get(code="R-NEW")
    assert response.url.startswith(f"{add}&release={created.pk}")
    assert str(client.get(response.url).context["form"]["release"].value()) == str(created.pk)

    for position, title in ((2, "Staging push"), (3, "Production push")):
        assert f'href="{add}' in client.get(change_url).content.decode()  # not only before the first
        # Saved, the stage goes back to its change, to plan the next (R5-XCUT-01).
        saved = client.post(add, _stage_data(s, draft, position, title), follow=True)
        [(back, _)] = saved.redirect_chain
        assert back.split("?")[0] == change_url
        assert [str(message) for message in saved.context["messages"]] == ["Stage saved."]
    assert draft.release_stages.count() == 2
    # The one eligible decider comes preselected on the first submission (R5-XCUT-04).
    assert f'<option value="{s["reviewer"].pk}" selected>' in client.get(change_url).content.decode()
    # The stage opens its change and its release.
    stage_page = client.get(
        reverse("management:release-record", args=["stages", draft.release_stages.first().pk])
    ).content.decode()
    assert f'href="{change_url}' in stage_page
    assert f'href="{reverse("management:release-record", args=["releases", s["release"].pk])}' in stage_page
    change = assess_change(draft, s["actor"], s["reviewer"])
    # The decider reads what to decide: the change and its stages (R5-XCUT-04).
    assert Notification.objects.get(
        recipient=s["reviewer"], dedup_key__startswith=f"change-submitted:{change.pk}:"
    ).message == (
        f"Change {change.external_reference} awaits your decision: {change.title} (2 release stages)."
    )
    change = decide_change(change, s["reviewer"], approve=True, notes="Approved scope")
    assert services.authorization_blockers(change) == []  # no second decision
    assert f'href="{add}' not in client.get(change_url).content.decode()


def test_a_change_without_release_stages_asks_for_a_decision_without_a_stage_count(release_setup, unit):
    s = release_setup
    change = assess_change(make_change(s, unit), s["actor"], s["reviewer"])
    assert change.release_stages.count() == 0
    assert Notification.objects.get(
        recipient=s["reviewer"], dedup_key__startswith=f"change-submitted:{change.pk}:"
    ).message == (f"Change {change.external_reference} awaits your decision: {change.title}.")


def test_linking_a_stage_to_an_approved_change_warns_before_saving(release_setup, unit, client):
    """R4-XCUT-02: the picker lists the approved changes it warns about; a re-displayed form says it."""
    s = release_setup
    change = _approved_with_stage(s, unit)
    other = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Production push",
        target=s["target"],
        executor=s["executor"],
        planned_start=change.planned_start,
        planned_end=change.planned_end,
    )
    client.force_login(s["actor"])
    edit = reverse("management:release-edit", args=["stages", other.pk])
    warning = gettext(
        "Change %(change)s is approved: adding this stage changes its authorized scope, and the change "
        "goes back for decision before its stages run."
    ) % {"change": change}
    widget = client.get(edit).context["form"].fields["change"].widget
    assert json.loads(widget.attrs["data-option-warnings"]) == {str(change.pk): warning}
    # The stage that already carries out the change is not warned about it.
    own = client.get(reverse("management:release-edit", args=["stages", s["stage"].pk]))
    assert json.loads(own.context["form"].fields["change"].widget.attrs["data-option-warnings"]) == {}
    response = client.post(edit, {**_stage_data(s, change, 2, ""), "title": ""})
    assert response.status_code == 200 and response.context["form_warning"] == warning


def test_only_the_acceptance_owner_is_offered_the_stage_acceptance(release_setup, unit, client):
    """R4-XCUT-06."""
    s = release_setup
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(state="DEPLOYED", acceptance_owner=s["reviewer"])
    url = reverse("management:release-record", args=["stages", s["stage"].pk])
    only = gettext("Only %(person)s accepts this stage.") % {"person": person_label(s["reviewer"])}
    client.force_login(s["actor"])
    page = client.get(url)
    assert "accept-stage" not in [row[0] for row in page.context["actions"]]
    assert page.context["acceptance_note"] == only
    with pytest.raises(ValidationError, match=re.escape(only)):
        accept_stage(actor=s["actor"], stage=s["stage"], notes="Works")
    client.force_login(s["reviewer"])
    page = client.get(url)
    assert (
        "accept-stage" in [row[0] for row in page.context["actions"]]
        and "acceptance_note" not in page.context
    )


def _policy_payload(s, unit, node):
    return {
        "title": "Routine deploy",
        "unit": str(unit.pk),
        "owner": s["actor"].pk,
        "code": "AUTO",
        "revision": 1,
        "valid_from": (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
        "valid_until": (timezone.now() + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M"),
        "max_risk_score": 25,
        "max_duration_minutes": 600,
        "max_uses": 100,
        "allowed_nodes": [str(node.pk)],
        "preconditions": "x",
        "test_plan": "x",
        "rollback_plan": "x",
        "mode": "AUTOMATIC",
        "review_due": str(timezone.localdate() + timedelta(days=20)),
    }


def test_a_change_policy_scope_takes_the_unit_topology_nodes_on_the_page_and_the_api(
    release_setup, unit, client
):
    """G08: the scope picker offered no topology node, so no policy could be created."""
    s = release_setup
    node = TopologyNode.objects.get(product=s["new"].product)
    client.force_login(s["actor"])
    url = reverse("management:service-management-create", args=["policies"])
    assert node in client.get(url).context["form"].fields["allowed_nodes"].queryset
    client.post(url, _policy_payload(s, unit, node))
    assert ChangePolicy.objects.filter(code="AUTO", allowed_nodes=node).exists()
    response = client.post(
        "/api/v1/management/service-management/policies/",
        {**_policy_payload(s, unit, node), "code": "AUTO-API"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content


def _production_stage(s, unit, *, automatic_rollback=False, activation_required=False):
    """A STANDARD change governing a production stage after the release's accepted staging stage."""
    from governance.release_models import DeploymentTarget, ReleaseItem, StageItem

    product_node = TopologyNode.objects.get(product=s["new"].product)
    service_node = TopologyNode.objects.get(service=s["service"].service)
    policy = ChangePolicy.objects.create(
        title="Routine deploy",
        unit=unit,
        owner=s["actor"],
        code="ROUTINE",
        revision=1,
        valid_from=timezone.now() - timedelta(days=1),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=25,
        max_duration_minutes=60,
        max_uses=5,
        preconditions="Backup verified",
        test_plan="Health check",
        rollback_plan="Restore snapshot",
        automatic_rollback=automatic_rollback,
        mode="AUTOMATIC",
        review_due=timezone.localdate() + timedelta(days=20),
    )
    policy.allowed_nodes.add(product_node, service_node)
    policy = services.approve_record(actor=s["reviewer"], record=policy)
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="OK",
    )
    change.target_nodes.add(service_node)
    production = DeploymentTarget.objects.create(unit=unit, environment="PRODUCTION", audience="General")
    stage = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Production",
        target=production,
        executor=s["executor"],
        change=change,
        planned_start=change.planned_start,
        planned_end=change.planned_end,
        activation_required=activation_required,
    )
    for item in ReleaseItem.objects.filter(release=s["release"]):
        StageItem.objects.create(stage=stage, item=item)
    services.authorize_standard(actor=s["actor"], change=change)
    approve_release(actor=s["actor"], release=s["release"])
    release_fixtures.callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Tested in staging")
    return stage, change


def test_a_production_deploy_is_refused_up_front_without_the_change_plan_action(release_setup, unit):
    """G12: the change's plan-action gate refused only the acceptance, after the deployment ran."""
    s = release_setup
    stage, change = _production_stage(s, unit)
    with pytest.raises(ValidationError, match="authorized plan action"):
        start_execution(actor=s["actor"], stage=stage)
    stage.refresh_from_db()
    assert stage.state == "PLANNED" and not stage.executions.exists()
    plan_source_execution(change)
    release_fixtures.callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
    accept_stage(actor=s["actor"], stage=stage, notes="Live and verified")
    stage.refresh_from_db()
    assert stage.state == "ACCEPTED"


def test_a_failed_production_stage_is_rolled_back_after_its_change_consolidated(release_setup, unit):
    """G11: the failure consolidates the change as FAILED; its rollback stays possible in the window."""
    s = release_setup
    stage, change = _production_stage(s, unit)
    plan_source_execution(change)
    operation = dispatch(start_execution(actor=s["actor"], stage=stage))
    release_fixtures.callback(operation, status="FAILED", failed=s["service"].target_key)
    stage.refresh_from_db()
    change.refresh_from_db()
    assert (stage.state, change.status) == ("FAILED", "FAILED")
    rollback = start_execution(actor=s["actor"], stage=stage, action="ROLLBACK", notes="Restore service")
    assert rollback.action == "ROLLBACK"


def test_a_deactivated_production_stage_is_activated_again_after_its_change_consolidated(release_setup, unit):
    """G11: acceptance consolidates the change as IMPLEMENTED; reactivation is still allowed."""
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    stage, change = _production_stage(s, unit, activation_required=True)
    plan_source_execution(change)
    release_fixtures.callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
    accept_stage(actor=s["actor"], stage=stage, notes="Functional acceptance")
    release_fixtures.callback(
        dispatch(start_execution(actor=s["actor"], stage=stage, action="ACTIVATE", notes="Go live"))
    )
    release_fixtures.callback(
        dispatch(start_execution(actor=s["actor"], stage=stage, action="DEACTIVATE", notes="Take down"))
    )
    stage.refresh_from_db()
    change.refresh_from_db()
    assert (stage.state, change.status) == ("DEPLOYED", "IMPLEMENTED")
    activation = start_execution(
        actor=s["actor"], stage=stage, action="ACTIVATE", notes="Restore availability"
    )
    assert activation.action == "ACTIVATE"


def test_execution_evidence_collection_supports_role_held_assessment(
    release_setup, local_baseline, user_factory
):
    from compliance.models import AssessmentCampaign, CampaignStatus, ControlAssessment, TestExecution
    from core.models import AccessRole, Holder, RoleAssignment
    from governance.service_management_models import ExecutionEvidenceCollection

    s = release_setup
    manager, baseline, _item = local_baseline
    grc_fixtures.activate(baseline, manager)
    program = baseline.program
    program_control = baseline.controls.first()
    exec_role = AccessRole.objects.create(code="EXEC_HOLDER_TEST", name="Executor role")
    holder_user = user_factory(role=None)
    non_holder = user_factory(role=None)
    RoleAssignment.objects.create(user=holder_user, role=exec_role, unit=program.unit)
    holder = Holder.objects.create(role=exec_role, unit=program.unit)

    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Role-held evidence",
        status=CampaignStatus.ACTIVE,
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=7),
        created_by=manager,
    )
    assessment = ControlAssessment.objects.create(
        campaign=campaign,
        program_control=program_control,
        executor=None,
        executor_holder=holder,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    test_execution = TestExecution.objects.create(assessment=assessment)

    valid_collection = ExecutionEvidenceCollection(
        title="Role-held evidence collection",
        unit=program.unit,
        owner=holder_user,
        stage=s["stage"],
        test_execution=test_execution,
    )
    valid_collection.full_clean()

    invalid_collection = ExecutionEvidenceCollection(
        title="Non-holder collection",
        unit=program.unit,
        owner=non_holder,
        stage=s["stage"],
        test_execution=test_execution,
    )
    with pytest.raises(ValidationError, match="executor"):
        invalid_collection.full_clean()


def test_partial_deactivate_failure_can_retry_and_clears_stale_error_and_blocker(release_setup, unit):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    stage, change = _production_stage(s, unit, activation_required=True)
    plan_source_execution(change)
    release_fixtures.callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
    accept_stage(actor=s["actor"], stage=stage, notes="Functional acceptance")
    release_fixtures.callback(
        dispatch(start_execution(actor=s["actor"], stage=stage, action="ACTIVATE", notes="Go live"))
    )

    with patch("governance.services.releases.project_catalog") as project_catalog:
        op = dispatch(start_execution(actor=s["actor"], stage=stage, action="DEACTIVATE", notes="Take down"))
        op.error = "Previous timeout"
        op.save(update_fields=["error"])
        release_fixtures.callback(op, status="FAILED", failed=s["service"].target_key)

    project_catalog.assert_not_called()
    op.refresh_from_db()
    stage.refresh_from_db()
    assert op.error == ""
    assert stage.state == "ACCEPTED"
    assert (
        DeploymentState.objects.get(target_environment=stage.target, product=s["new"].product).available_id
        is None
    )
    assert (
        DeploymentState.objects.get(
            target_environment=stage.target, service=s["service"].service
        ).available_id
        == s["service"].pk
    )

    stage.blocker = "Temporary blocker"
    stage.blocker_i18n = {"key": "blocker.temp"}
    stage.save(update_fields=["blocker", "blocker_i18n"])
    retry = start_execution(actor=s["actor"], stage=stage, action="DEACTIVATE", notes="Retry take down")
    assert [item["item_key"] for item in retry.payload["items"]] == [s["service"].target_key]
    stage.refresh_from_db()
    assert (stage.blocker, stage.blocker_i18n) == ("", {})
    release_fixtures.callback(dispatch(retry))
    stage.refresh_from_db()
    assert stage.state == "DEPLOYED"
    assert not DeploymentState.objects.filter(
        target_environment=stage.target, available__isnull=False
    ).exists()


def test_deactivate_rejected_when_all_stage_items_already_unavailable(release_setup, unit):
    from governance.services.release_activation import validate_activation

    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    stage, change = _production_stage(s, unit, activation_required=True)
    plan_source_execution(change)
    release_fixtures.callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
    accept_stage(actor=s["actor"], stage=stage, notes="Functional acceptance")
    release_fixtures.callback(
        dispatch(start_execution(actor=s["actor"], stage=stage, action="ACTIVATE", notes="Go live"))
    )

    stage.refresh_from_db()
    DeploymentState.objects.filter(target_environment=stage.target).update(available=None)
    before_count = stage.executions.count()

    with pytest.raises(ValidationError, match="currently available to deactivate"):
        validate_activation(stage, s["actor"], "DEACTIVATE")
    with pytest.raises(ValidationError, match="currently available to deactivate"):
        start_execution(actor=s["actor"], stage=stage, action="DEACTIVATE", notes="No-op deactivate")

    stage.refresh_from_db()
    assert stage.state == "ACCEPTED"
    assert stage.executions.count() == before_count
