import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.models import ChangeAssessment, ReferenceValue, TopologyNode
from governance.release_models import DeploymentState
from governance.service_management_models import ServiceImprovement
from governance.services import service_management as services
from integrations.models import GLPIConnection
from integrations.operational_models import OperationalRecord
from integrations.operations import import_record
from tests.support import releases as release_fixtures
from tests.support.client import without_analysis_html
from tests.support.releases import make_agreement, observation_values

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
    current = "overview" if entry else "improvements"
    assert [link["key"] for link in links if link["active"]] == [current]
    assert ("policies" in {link["key"] for link in links}) is not restricted
    if filtered:
        assert all(link["url"].endswith("?service=" + str(unit.pk)) for link in links)
    menu = re.search(
        r'<nav[^>]*aria-label="Service management"[^>]*>(.*?)</nav>',
        without_analysis_html(response.content.decode()),
        re.S,
    ).group(1)
    assert menu.count('aria-current="page"') == 1
    assert re.search(
        r'aria-current="page">{}</a>'.format("Overview" if entry else "Continual improvement"), menu
    )


make_policy = release_fixtures.make_policy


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


@pytest.mark.locale("pt-br")
def test_service_management_detail_shows_readable_values(client, release_setup, unit):
    s = release_setup
    agreement = make_agreement(s, unit)
    client.force_login(s["actor"])
    page = client.get(reverse("management:service-management-detail", args=["agreements", agreement.pk]))
    html = page.content.decode()
    assert page.status_code == 200
    assert agreement.valid_until.isoformat() not in html
    assert agreement.valid_until.strftime("%d/%m/%Y") in html
    assert "+00:00" not in html


@pytest.mark.locale("pt-br")
def test_capacity_metric_detail_shows_localized_observation_date(client, release_setup, unit):
    s = release_setup
    metric = make_capacity_metric(s, unit)
    observation = services.ingest_capacity(
        actor=s["actor"], values=capacity_values(s, unit, metric, 850, "e-date")
    )
    client.force_login(s["actor"])
    page = client.get(reverse("management:service-management-detail", args=["capacity-metrics", metric.pk]))
    html = page.content.decode()
    assert page.status_code == 200
    assert timezone.localtime(observation.measured_at).strftime("%d/%m/%Y") in html
    assert "+00:00" not in html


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


@pytest.mark.parametrize("zone", ["America/Sao_Paulo", "Asia/Tokyo"])
def test_agreement_coverage_uses_local_half_open_windows(release_setup, unit, zone):
    from datetime import UTC, datetime, time
    from zoneinfo import ZoneInfo

    from governance.service_management_models import ServiceAgreement
    from governance.services.service_outcomes import agreement_coverage

    s = release_setup
    agreement = make_agreement(s, unit)
    day = timezone.localdate()
    ServiceAgreement.objects.filter(pk=agreement.pk).update(valid_from=day, valid_until=day)
    local_start = datetime.combine(day, time.min, tzinfo=ZoneInfo(zone))
    start = local_start.astimezone(UTC)
    end = start + timedelta(days=1)
    with timezone.override(zone):
        assert agreement_coverage(s["actor"], start - timedelta(days=1), start) == []
        assert agreement_coverage(s["actor"], end, end + timedelta(days=1)) == []
        assert agreement_coverage(s["actor"], start, start) == []
        values = observation_values(s, unit, agreement, availability="100", resolution_minutes=20)
        values.update(period_start=start, period_end=end, quality="COMPLETE")
        services.ingest_observation(actor=s["actor"], values=values)
        [row] = agreement_coverage(s["actor"], start, end)
        assert row["quality"] == "COMPLETE"
        assert row["coverage_percent"] == 100


def test_agreement_coverage_measures_elapsed_time_across_daylight_saving(release_setup, unit):
    from datetime import UTC, date, datetime, time
    from zoneinfo import ZoneInfo

    from governance.service_management_models import ServiceAgreement
    from governance.services.service_outcomes import agreement_coverage

    s = release_setup
    agreement = make_agreement(s, unit)
    day = date(2026, 3, 8)  # New York's 23-hour spring-forward day.
    ServiceAgreement.objects.filter(pk=agreement.pk).update(valid_from=day, valid_until=day)
    start = datetime.combine(day, time.min, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    end = start + timedelta(hours=23)
    with timezone.override("America/New_York"):
        values = observation_values(s, unit, agreement, availability="100", resolution_minutes=20)
        values.update(period_start=start, period_end=start + (end - start) / 2, quality="COMPLETE")
        services.ingest_observation(actor=s["actor"], values=values)
        [row] = agreement_coverage(s["actor"], start - timedelta(hours=1), end + timedelta(hours=1))
        assert row["coverage_percent"] == 50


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


def test_low_priority_source_updates_do_not_trigger_high_priority_rules(release_setup, unit):
    from integrations.operational_models import OperationalReferral, OperationalRule
    from integrations.operations import evaluate_rules

    s = release_setup
    connection = GLPIConnection.objects.create(
        name="Priority source",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    values = {"type": 1, "name": "Incident", "status": 2, "date": timezone.now().isoformat()}
    high = import_record(connection, "Ticket", {**values, "id": 1, "priority": 5})
    low = import_record(connection, "Ticket", {**values, "id": 2, "priority": 1})
    for record in (high, low):
        record.service = s["service"].service
        record.save()
    OperationalRule.objects.create(
        title="Priority recurrence",
        unit=unit,
        owner=s["actor"],
        service=high.service,
        kind="INCIDENT",
        minimum_priority=4,
        occurrences=1,
        enabled=True,
        expected_result="Investigate",
    )
    evaluate_rules(low)
    assert not OperationalReferral.objects.exists()
    evaluate_rules(high)
    assert OperationalReferral.objects.filter(record=high).count() == 1


def test_revoked_rule_owner_does_not_block_operational_fact_ingestion(release_setup, unit, user_factory):
    from integrations.operational_models import OperationalReferral, OperationalRule

    s = release_setup
    owner = user_factory(role=None)
    connection = GLPIConnection.objects.create(
        name="Revoked rule",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=s["actor"],
    )
    values = {
        "id": 7,
        "type": 1,
        "name": "Incident",
        "status": 2,
        "priority": 5,
        "date": timezone.now().isoformat(),
    }
    record = import_record(connection, "Ticket", values)
    record.service = s["service"].service
    record.save()
    OperationalRule.objects.create(
        title="Stale rule",
        unit=unit,
        owner=owner,
        service=record.service,
        kind="INCIDENT",
        occurrences=1,
        enabled=True,
        expected_result="Investigate",
    )
    record = import_record(connection, "Ticket", {**values, "status": 6})
    record.refresh_from_db()
    assert record.status == "6"
    assert not OperationalReferral.objects.exists()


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
    from decimal import Decimal

    metric = make_capacity_metric(
        release_setup,
        unit,
        capacity=Decimal("0.0001"),
        warning_percent=Decimal("0.01"),
        critical_percent=Decimal("0.02"),
    )
    metric.refresh_from_db()
    metric.full_clean()
    with pytest.raises(ValidationError):
        make_capacity_metric(release_setup, unit, capacity=Decimal("0"))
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


def test_capacity_forecast_of_a_steady_fractional_series_has_no_date(release_setup, unit):
    from datetime import UTC, datetime
    from decimal import Decimal

    s = release_setup
    metric = make_capacity_metric(s, unit)
    base = datetime(2026, 9, 1, 10, 17, 23, 456789, tzinfo=UTC)
    # A constant reading at these moments leaves a ~4e-28 regression slope that overflowed the date.
    for event, minutes in (("s1", 833), ("s2", 21284), ("s3", 17741)):
        values = capacity_values(s, unit, metric, Decimal("118.4"), event)
        values["measured_at"] = base + timedelta(minutes=minutes)
        services.ingest_capacity(actor=s["actor"], values=values)
    assert metric.observations.count() == 3
    assert services.forecast_capacity(metric) is None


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


def test_service_management_edit_keeps_a_technical_current_owner(client, release_setup, unit, user_factory):
    from core.models import UserIdentity

    s = release_setup
    agreement = make_agreement(s, unit)
    bot = user_factory(unit=unit)
    UserIdentity.objects.filter(user=bot).update(technical_account=True)
    type(agreement).objects.filter(pk=agreement.pk).update(owner=bot)
    client.force_login(s["actor"])
    response = client.get(reverse("management:service-management-edit", args=["agreements", agreement.pk]))
    assert bot in response.context["form"].fields["owner"].queryset


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_observation_ingest_locks_the_task_graph_before_the_agreement(release_setup, unit):
    from decimal import Decimal

    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    s = release_setup
    agreement = make_agreement(s, unit)
    values = observation_values(s, unit, agreement, availability=Decimal("98.50"), resolution_minutes=80)
    values["quality"] = "COMPLETE"
    # The projected measurement is a task source whose save takes the graph lock: ingesting takes it
    # before the agreement row, as an agreement or measurement edit does.
    with advisory_lock_before_rows("governance_serviceagreement", GRAPH_LOCK):
        services.ingest_observation(actor=s["actor"], values=values)


def test_consecutive_observation_windows_project_to_consecutive_measurements(release_setup, unit):
    """G10: a half-open window [d1, d2) is the measurement of d1, so [d2, d3) no longer overlaps it."""
    from datetime import datetime, time

    from governance.models import IndicatorMeasurement

    s = release_setup
    agreement = make_agreement(s, unit)
    today = timezone.localdate()
    days = [today - timedelta(days=offset) for offset in (3, 2, 1)]

    def midnight(day):
        return timezone.make_aware(datetime.combine(day, time.min))

    for number, (start, end) in enumerate(zip(days, days[1:], strict=False)):
        services.ingest_observation(
            actor=s["actor"],
            values=observation_values(s, unit, agreement)
            | {"quality": "COMPLETE", "availability": "99.90", "resolution_minutes": 60}
            | {"external_id": f"day-{number}", "period_start": midnight(start), "period_end": midnight(end)},
        )
    periods = IndicatorMeasurement.objects.filter(indicator=agreement.indicator).order_by("period_start")
    assert list(periods.values_list("period_start", "period_end")) == [(days[0], days[0]), (days[1], days[1])]
