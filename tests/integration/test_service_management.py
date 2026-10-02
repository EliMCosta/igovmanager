import hashlib
import json
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Notification, RoleAssignment
from governance.models import ChangeAssessment, ChangeStatus, ReferenceValue, TopologyNode
from governance.release_models import DeploymentState
from governance.service_management_models import ChangePolicy, ChangeReview, ServiceImprovement
from governance.services import service_management as services
from governance.services.oversight import assess_change, close_change, decide_change
from governance.services.releases import accept_stage, approve_release, start_execution
from integrations.models import GLPIConnection
from integrations.operational_models import OperationalRecord
from integrations.operations import import_record
from integrations.release_transport import apply_callback
from tests.support import grc_integration as grc_fixtures
from tests.support import releases as release_fixtures
from tests.support.client import without_analysis, without_analysis_html

catalog_factory = grc_fixtures.catalog_factory
local_baseline = grc_fixtures.local_baseline

dispatch = release_fixtures.dispatch
release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup

pytestmark = pytest.mark.django_db


@pytest.mark.locale("en")
@pytest.mark.parametrize("entry", [True, False])
@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("restricted", [True, False])
def test_service_navigation_selects_resource_independently_of_url(
    client, user_factory, unit, entry, filtered, restricted
):
    role = AccessRole.objects.create(code="SERVICE_NAV", name="Service navigation")
    capabilities = Capability.objects.all()
    if restricted:
        capabilities = capabilities.filter(
            code__in=granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE)
        )
    role.capabilities.set(capabilities)
    actor = user_factory(role=role)
    client.force_login(actor)
    url = (
        reverse("management:service-management")
        if entry
        else reverse("management:service-management-list", args=["improvements"])
    )
    query = {"service": str(unit.pk), "q": "missing", "page": "2"} if filtered else {}
    response = client.get(url, query)
    assert response.status_code == 200
    links = response.context["resource_navigation"]
    assert [link["key"] for link in links if link["active"]] == ["improvements"]
    assert ("policies" in {link["key"] for link in links}) is not restricted
    if filtered:
        assert all(link["url"].endswith("?service=" + str(unit.pk)) for link in links)
    menu = re.search(
        r'<nav[^>]*aria-label="Service management"[^>]*>(.*?)</nav>',
        without_analysis_html(response.content.decode()),
        re.S,
    ).group(1)
    assert menu.count('aria-current="page"') == 1
    assert re.search(r'aria-current="page">Continual improvement</a>', menu)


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
    with pytest.raises(ValidationError):
        services.verify_record(actor=s["actor"], record=item, notes="Done")
    item = services.verify_record(actor=s["reviewer"], record=item, notes="Still fails", effective=False)
    assert item.effective is False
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


def test_glpi_projection_retains_local_governance_and_ignores_old_events(release_setup, unit):
    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Operational GLPI",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    payload = {
        "id": 42,
        "type": 1,
        "name": "Service incident",
        "status": 2,
        "priority": 4,
        "date_mod": "2026-09-14T12:00:00Z",
    }
    record = import_record(connection, "Ticket", payload)
    record.service = s["service"].service
    record.save()
    repeated = import_record(
        connection, "Ticket", {**payload, "status": 1, "date_mod": "2026-09-13T12:00:00Z"}
    )
    assert repeated.pk == record.pk and repeated.status == "2"
    assert repeated.service_id == record.service_id
    assert OperationalRecord.objects.count() == 1


def test_glpi_sync_reads_operational_records_incrementally(release_setup, unit, monkeypatch):
    from integrations import jobs
    from integrations.glpi import LegacyGLPIClient
    from integrations.models import ExternalMapping, SyncState

    s = release_setup
    watermark = timezone.now() - timedelta(minutes=15)
    connection = GLPIConnection.objects.create(
        name="Operational GLPI",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
        operational_synced_at=watermark,
    )
    ticket = {"type": 1, "status": 2, "priority": 3}
    import_record(connection, "Ticket", {**ticket, "id": 1, "date_mod": watermark.isoformat()})
    ExternalMapping.objects.create(
        connection=connection,
        entity_type="TICKET",
        external_type="Ticket",
        external_id="2",
        state=SyncState.ERROR,
    )
    remote = {
        2: {**ticket, "id": 2, "date_mod": (watermark - timedelta(days=10)).isoformat()},
        3: {**ticket, "id": 3, "date_mod": (watermark - timedelta(minutes=30)).isoformat()},
        4: {**ticket, "id": 4, "date_mod": (watermark - timedelta(days=1)).isoformat()},
    }
    listed = []

    def raw_list(item_type, *, start, limit, is_deleted, newest_first):
        listed.append((item_type, newest_first))
        return [remote[3], remote[4]] if item_type == "Ticket" and not is_deleted else []

    client = LegacyGLPIClient(connection)
    monkeypatch.setattr(client, "_raw_list", raw_list)
    monkeypatch.setattr(client, "get", lambda item_type, external_id: remote[int(external_id)])
    monkeypatch.setattr(jobs, "client_for", lambda _: client)

    jobs.sync_connection({"connection_id": str(connection.pk)})

    # 3 is within the overlap, 4 is older than the watermark, 2 is a failed record retried directly.
    assert set(OperationalRecord.objects.values_list("external_id", flat=True)) == {"1", "2", "3"}
    assert all((item_type, True) in listed for item_type in ("Ticket", "Problem", "Change"))
    assert ("Computer", False) in listed
    assert ExternalMapping.objects.get(external_type="Ticket", external_id="2").state == SyncState.SYNCED


def test_service_management_views_and_api_are_scoped(client, release_setup, unit, other_unit, user_factory):
    s = release_setup
    policy = make_policy(s, unit)
    client.force_login(s["actor"])
    assert client.get("/manage/management/service-management/policies/").status_code == 200
    assert client.get(f"/manage/management/service-management/policies/{policy.pk}/").status_code == 200
    assert client.get("/manage/management/service-management/policies/create/").status_code == 200
    assert client.get("/api/v1/management/service-management/policies/").status_code == 200
    other = user_factory(role=None)
    RoleAssignment.objects.create(user=other, role=s["actor"].role_assignments.first().role, unit=other_unit)
    client.force_login(other)
    assert client.get(f"/api/v1/management/service-management/policies/{policy.pk}/").status_code == 404
    assert client.get(f"/manage/management/service-management/policies/{policy.pk}/").status_code == 404


def make_agreement(s, unit, contract=None):
    from decimal import Decimal

    from governance.models import PerformanceIndicator
    from governance.service_management_models import ServiceAgreement

    indicator = PerformanceIndicator.objects.create(
        code="SLA-TEST",
        name="Availability",
        description="Measured availability",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service if not contract else None,
        contract=contract,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"}
        )[0],
        direction="AT_LEAST",
        target_value=Decimal("99.50"),
        warning_value=Decimal("99.00"),
        periodicity="MONTHLY",
        calculation_method="External measurement",
    )
    agreement = ServiceAgreement.objects.create(
        title="Citizen service",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service,
        audience="Citizens",
        valid_from=timezone.localdate() - timedelta(days=30),
        valid_until=timezone.localdate() + timedelta(days=30),
        calendar="24x7",
        contract=contract,
        supplier_commitment="Contracted service levels" if contract else "",
        availability_target="99.50",
        response_minutes=30,
        resolution_minutes=120,
        indicator=indicator,
    )
    return services.approve_record(actor=s["reviewer"], record=agreement)


def observation_values(s, unit, agreement, **extra):
    return dict(
        title="Measured service",
        unit=unit,
        owner=s["actor"],
        agreement=agreement,
        source="monitor",
        external_id="event-1",
        period_start=timezone.now() - timedelta(days=1),
        period_end=timezone.now(),
        method="Monitor probe",
        evidence="Monitor export SHA-256",
        quality="INCOMPLETE",
        response_minutes=60,
        **extra,
    )


def test_incomplete_measurement_opens_one_improvement_without_fake_availability(release_setup, unit):
    from governance.service_management_models import ServiceObservation

    s = release_setup
    agreement = make_agreement(s, unit)
    values = observation_values(s, unit, agreement)
    record = services.ingest_observation(actor=s["actor"], values=values)
    assert record.measurement_id is None
    assert ServiceImprovement.objects.filter(observation=record).count() == 1
    assert services.ingest_observation(actor=s["actor"], values=values).pk == record.pk
    assert ServiceObservation.objects.count() == 1
    with pytest.raises(ValidationError):
        services.ingest_observation(actor=s["actor"], values={**values, "response_minutes": 61})
    from governance.services.service_outcomes import outcomes

    assert outcomes(s["actor"])["agreement_compliance_percent"] is None


def test_observation_http_replay_is_idempotent(client, release_setup, unit):
    s = release_setup
    agreement = make_agreement(s, unit)
    values = observation_values(s, unit, agreement)
    data = {
        key: str(value.pk)
        if hasattr(value, "pk")
        else value.isoformat()
        if hasattr(value, "isoformat")
        else value
        for key, value in values.items()
    }
    client.force_login(s["actor"])
    first = client.post(
        "/api/v1/management/service-management/observations/", data, content_type="application/json"
    )
    assert first.status_code == 201, first.content
    repeated = client.post(
        "/api/v1/management/service-management/observations/", data, content_type="application/json"
    )
    assert repeated.status_code == 201, repeated.content
    assert repeated.json()["id"] == first.json()["id"]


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


def test_complete_observation_creates_draft_indicator_and_explicit_coverage(release_setup, unit):
    from decimal import Decimal

    from governance.services.service_outcomes import agreement_coverage

    s = release_setup
    agreement = make_agreement(s, unit)
    values = observation_values(s, unit, agreement, availability=Decimal("98.50"), resolution_minutes=80)
    values["quality"] = "COMPLETE"
    record = services.ingest_observation(actor=s["actor"], values=values)
    assert record.measurement.actual_value == Decimal("98.50")
    assert record.measurement.state == "DRAFT"
    rows = agreement_coverage(s["actor"], values["period_start"], values["period_end"])
    assert rows[0]["quality"] == "COMPLETE"
    rows = agreement_coverage(s["actor"], values["period_start"] - timedelta(days=1), values["period_end"])
    assert rows[0]["quality"] == "INCOMPLETE"


def test_new_release_scope_invalidates_recorded_change_authorization(release_setup, unit):
    s = release_setup
    change = make_change(s, unit)
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Approved scope")
    assert services.authorization_blockers(change) == []
    s["stage"].change = change
    s["stage"].save()
    assert services.authorization_blockers(change)


def test_observed_configuration_drift_does_not_replace_expected_state(release_setup, unit):
    s = release_setup
    from governance.services.releases import confirm_baseline

    confirm_baseline(
        actor=s["actor"], target=s["target"], version=s["old"], notes="Confirmed installed baseline"
    )
    row = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    original = row.installed_id
    values = dict(
        title="Observed environment",
        unit=unit,
        owner=s["actor"],
        deployment=row,
        observed_version=s["new"],
        observed_at=timezone.now(),
        source="inventory",
        external_id="scan-1",
        evidence="Signed inventory scan",
    )
    observed = services.observe_configuration(actor=s["actor"], values=values)
    row.refresh_from_db()
    assert row.installed_id == original
    assert observed.drift is True
    assert services.observe_configuration(actor=s["actor"], values=values).pk == observed.pk
    assert ServiceImprovement.objects.filter(source_key=f"configuration:{observed.pk}").count() == 1


def test_problem_can_start_one_change_with_prefilled_context(client, release_setup, unit):
    from django.urls import reverse

    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Problem source",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(
        connection, "Problem", {"id": 8, "name": "Investigate recurring outage", "status": 2}
    )
    client.force_login(s["actor"])
    url = reverse("management:change-create") + f"?source={record.pk}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"].initial["title"] == record.title
    reference = ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    values = dict(
        title=record.title,
        description="Investigate and correct the confirmed operational problem",
        unit=str(unit.pk),
        owner=s["actor"].pk,
        requester=s["actor"].pk,
        change_type=str(reference.pk),
        planned_start=timezone.now().isoformat(),
        planned_end=(timezone.now() + timedelta(minutes=30)).isoformat(),
        likelihood=1,
        operational_class="NORMAL",
        target_nodes=[str(TopologyNode.objects.get(product=s["new"].product).pk)],
    )
    response = client.post(url, values)
    assert response.status_code == 302, response.context["form"].errors
    record.refresh_from_db()
    assert record.change.title == record.title
    assert client.post(url, values).status_code == 302
    assert ChangeAssessment.objects.count() == 1
    assert (
        client.get(
            reverse("management:service-management-detail", args=["operations", record.pk])
        ).status_code
        == 200
    )


def test_operational_analysis_referrals_are_deduplicated(release_setup, unit):
    from integrations.operational_models import OperationalReferral, OperationalRule
    from integrations.operations import evaluate_rules

    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Rule source",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    record = import_record(
        connection,
        "Ticket",
        {
            "id": 9,
            "type": 1,
            "name": "Failure",
            "status": 2,
            "priority": 4,
            "date": timezone.now().isoformat(),
        },
    )
    record.service = s["service"].service
    record.save()
    OperationalRule.objects.create(
        title="Analyze recurrence",
        unit=unit,
        owner=s["actor"],
        service=record.service,
        kind="INCIDENT",
        occurrences=1,
        enabled=True,
        expected_result="Identify the cause",
    )
    evaluate_rules(record)
    evaluate_rules(record)
    assert OperationalReferral.objects.count() == 1
    assert ServiceImprovement.objects.count() == 1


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
        url="https://external.example/management/releases/records/stages/reference/",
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


def test_service_measurements_prepare_contract_draft_without_automatic_acceptance(release_setup, unit):
    from decimal import Decimal

    from governance.models import Contract, Supplier
    from governance.services.oversight import approve_measurement, submit_measurement
    from tests.support.planning_helpers import plan_execution

    s = release_setup
    supplier = Supplier.objects.create(legal_name="Service supplier")
    contract = Contract.objects.create(
        number="SERVICE-1", year=2026, object="Service provision", supplier=supplier, unit=unit
    )
    agreement = make_agreement(s, unit, contract=contract)
    values = observation_values(s, unit, agreement, availability=Decimal("99.90"), resolution_minutes=80)
    values["quality"], values["response_minutes"] = "COMPLETE", 10
    record = services.ingest_observation(actor=s["actor"], values=values)
    args = dict(
        actor=s["actor"],
        agreement=agreement,
        reference_month=timezone.localdate().replace(day=1),
        gross_amount=Decimal("100"),
        recommendation="ACCEPT",
        notes="Review imported service evidence",
    )
    with pytest.raises(ValidationError):
        services.prepare_contract_review(**args)
    plan_execution(indicator=agreement.indicator)
    submit_measurement(record.measurement, s["actor"], s["reviewer"])
    approve_measurement(record.measurement, s["reviewer"])
    review = services.prepare_contract_review(**args)
    assert review.state == "DRAFT"
    assert review.approved_at is None
    assert review.measurements.get().pk == record.measurement_id


def test_authorization_context_is_internal_and_incident_association_is_rechecked(client, release_setup, unit):
    from governance.serializers import ChangeAssessmentSerializer
    from integrations.operations import confirm_correlation

    s = release_setup
    change = make_change(s, unit)
    # The change overlaps the stage window, so it must govern the stage rather than conflict with it.
    s["stage"].change = change
    s["stage"].save()
    change = assess_change(change, s["actor"], s["reviewer"])
    change = decide_change(change, s["reviewer"], approve=True, notes="Authorized")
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


def make_capacity_metric(s, unit, **extra):
    from governance.service_management_models import CapacityMetric

    return CapacityMetric.objects.create(
        **{
            "title": "Storage",
            "unit": unit,
            "owner": s["actor"],
            "service": s["service"].service,
            "resource_kind": "TECHNICAL",
            "unit_of_measure": "GB",
            "capacity": 1000,
            **extra,
        }
    )


def capacity_values(s, unit, metric, value, event, days_ago=0):
    return dict(
        title="Storage usage",
        unit=unit,
        owner=s["actor"],
        metric=metric,
        source="monitor",
        external_id=event,
        measured_at=timezone.now() - timedelta(days=days_ago),
        value=value,
    )


def test_capacity_metric_thresholds_are_ordered(release_setup, unit):
    with pytest.raises(ValidationError):
        make_capacity_metric(release_setup, unit, warning_percent=95, critical_percent=80)


def test_capacity_replay_and_threshold_improvements(release_setup, unit):
    from decimal import Decimal

    s = release_setup
    metric = make_capacity_metric(s, unit)
    values = capacity_values(s, unit, metric, 850, "e1")
    record = services.ingest_capacity(actor=s["actor"], values=values)
    assert record.utilization == Decimal("85.00") and record.capacity == 1000
    assert services.ingest_capacity(actor=s["actor"], values=values).pk == record.pk
    with pytest.raises(ValidationError):
        services.ingest_capacity(actor=s["actor"], values={**values, "value": 860})
    improvement = ServiceImprovement.objects.get(capacity_observation__metric=metric)
    assert improvement.priority == "NORMAL" and improvement.service == metric.service
    services.ingest_capacity(actor=s["actor"], values=capacity_values(s, unit, metric, 870, "e2"))
    assert ServiceImprovement.objects.filter(capacity_observation__metric=metric).count() == 1
    services.ingest_capacity(actor=s["actor"], values=capacity_values(s, unit, metric, 960, "e3"))
    improvement.refresh_from_db()
    assert improvement.priority == "HIGH"
    assert ServiceImprovement.objects.filter(capacity_observation__metric=metric).count() == 1


def test_capacity_forecast_opens_improvement_before_threshold(release_setup, unit):
    s = release_setup
    metric = make_capacity_metric(s, unit)
    for value, event, days_ago in ((600, "f1", 20), (650, "f2", 10)):
        services.ingest_capacity(
            actor=s["actor"], values=capacity_values(s, unit, metric, value, event, days_ago)
        )
    assert services.forecast_capacity(metric) is None
    assert not ServiceImprovement.objects.filter(capacity_observation__metric=metric).exists()
    services.ingest_capacity(actor=s["actor"], values=capacity_values(s, unit, metric, 700, "f3"))
    reached = services.forecast_capacity(metric)
    assert abs((reached - timezone.now()).days - 20) <= 1  # +50 GB every 10 days, 100 GB to go.
    assert ServiceImprovement.objects.get(capacity_observation__metric=metric).priority == "NORMAL"


def test_capacity_api_is_unit_scoped(client, release_setup, unit, other_unit, user_factory):
    s = release_setup
    metric = make_capacity_metric(s, unit)
    data = {
        key: str(value.pk)
        if hasattr(value, "pk")
        else value.isoformat()
        if hasattr(value, "isoformat")
        else value
        for key, value in capacity_values(s, unit, metric, 100, "api-1").items()
    }
    url = "/api/v1/management/service-management/capacity-observations/"
    client.force_login(s["actor"])
    first = client.post(url, data, content_type="application/json")
    assert first.status_code == 201, first.content
    assert client.post(url, data, content_type="application/json").json()["id"] == first.json()["id"]
    for page in ("capacity-metrics/", "capacity-metrics/create/", "capacity-observations/create/"):
        assert client.get(f"/manage/management/service-management/{page}").status_code == 200
    detail = client.get(f"/manage/management/service-management/capacity-metrics/{metric.pk}/")
    assert detail.status_code == 200 and "No rising trend" in without_analysis_html(detail.content.decode())
    other = user_factory(role=None)
    RoleAssignment.objects.create(user=other, role=s["actor"].role_assignments.first().role, unit=other_unit)
    client.force_login(other)
    assert client.post(
        url, {**data, "external_id": "api-2"}, content_type="application/json"
    ).status_code in {
        400,
        403,
    }
    assert client.get(f"{url}{first.json()['id']}/").status_code == 404


def test_service_management_list_uses_shared_filters_and_empty_state(client, release_setup, unit):
    client.force_login(release_setup["actor"])
    response = client.get("/manage/management/service-management/policies/", {"q": "no such policy"})
    assert response.status_code == 200
    assert response.context["active_filter"]
    assert b'id="list-filter-q"' in response.content
    assert b"empty-state" in response.content
    unsafe = client.get(
        "/manage/management/service-management/policies/", {"service": "x&q=kept", "q": "kept"}
    )
    assert unsafe.context["clear_filter_url"].endswith("?service=x%26q%3Dkept")
