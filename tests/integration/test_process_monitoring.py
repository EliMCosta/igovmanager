from decimal import Decimal

import pytest
from django.contrib.messages import ERROR, INFO
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils.translation import gettext

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.services import bpm, process_monitoring
from tests.support.bpm import approve as approve
from tests.support.bpm import start as start
from tests.support.it_processes import make_process as make_process
from tests.support.process_monitoring import context as _fixture_context
from tests.support.process_monitoring import measure as measure
from work import services as work

context = _fixture_context

pytestmark = pytest.mark.django_db


def test_monitoring_only_approved_past_measurements_and_trend(context):
    author, _, process, _ = context
    measure(context, age=120, value="10")
    latest = measure(context, age=60, value="8")
    measure(context, age=1, value="1", approved=False)
    measure(context, age=-10, value="1")
    dashboard = process_monitoring.workspace(author, process)
    row = dashboard["monitoring_rows"][0]
    assert row["latest"] == latest
    assert len(row["history"]) == 2
    assert row["stale"] and row["deviation"]
    assert dashboard["deviation_count"] == dashboard["measurement_gap_count"] == 1
    assert row["trend"]  # Direction-aware trend is also tested numerically below.


@pytest.mark.parametrize(
    "direction,older,newer,expected",
    [
        ("AT_MOST", "10", "8", "Improving"),
        ("AT_LEAST", "3", "2", "Worsening"),
        ("EXACT", "1", "3", "Improving"),
        ("AT_MOST", "4", "4", "Unchanged"),
    ],
)
def test_monitoring_trend_respects_indicator_direction(context, direction, older, newer, expected):
    from django.utils.translation import override

    author, _, process, indicator = context
    indicator.direction = direction
    indicator.warning_value = None
    indicator.save()
    measure(context, age=30, value=older)
    measure(context, value=newer)
    with override("en"):
        assert process_monitoring.workspace(author, process)["monitoring_rows"][0]["trend"] == expected


def test_measurement_origin_is_bound_authorized_and_preserved(context, client):
    author, _, process, indicator = context
    origin = measure(context)
    client.force_login(author)
    url = reverse("management:bpm-start", args=[process.pk]) + f"?measurement={origin.pk}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"].fields["indicator"].disabled
    assert response.context["form"].initial["indicator"] == indicator.pk
    response = client.post(
        url,
        {
            "title": "Reduce delay",
            "problem": "Late responses",
            "expected_outcome": "Meet target",
            "due_date": process.next_review,
            "priority": "HIGH",
            "priority_reason": "Protect the service commitment",
            "target_value": "4",
            "indicator": "invalid",
        },
    )
    assert response.status_code == 302
    cycle = process.bpm_cycles.get()
    assert cycle.origin_measurement == origin
    assert Decimal(cycle.origin_snapshot["actual"]) == Decimal("8")
    assert cycle.indicator == indicator
    cycle.origin_snapshot = {}
    with pytest.raises(ValidationError):
        cycle.save()


def test_origin_wrong_process_or_inaccessible_is_rejected(context, client, user_factory, other_unit):
    author, reviewer, process, indicator = context
    origin = measure(context)
    other = make_process(process.unit, author, code="SECOND")
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            other,
            title="Wrong",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            origin_measurement=origin,
        )
    client.force_login(user_factory(unit=other_unit))
    assert (
        client.get(reverse("management:bpm-start", args=[process.pk]), {"measurement": origin.pk}).status_code
        == 404
    )
    client.force_login(author)
    draft = measure(context, age=1, approved=False)
    with pytest.raises(PermissionDenied):
        bpm.start(
            author,
            process,
            title="Draft",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            origin_measurement=draft,
        )
    assert (
        client.get(reverse("management:bpm-start", args=[process.pk]), {"measurement": draft.pk}).status_code
        == 404
    )


def test_readiness_work_blocks_adoption_and_preserves_approved_scope(context):
    author, reviewer, process, _ = context
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get())
    cycle.refresh_from_db()
    tasks = [
        bpm.refer(author, cycle, kind="task", reason=area, create=True, readiness_area=area)
        for area in ("PROCEDURE", "TRAINING")
    ]
    assert tasks[0].pk != tasks[1].pk
    assert (
        bpm.refer(author, cycle, kind="task", reason="TRAINING", create=True, readiness_area="TRAINING").pk
        == tasks[1].pk
    )
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    assert len(cycle.approval_snapshot["operational_readiness"]) == 2
    with pytest.raises(ValidationError):
        bpm.transition(author, cycle, "adopt", evidence="Not ready", version=cycle.version)
    with pytest.raises(ValidationError):
        bpm.refer(author, cycle, kind="task", key=tasks[0].key, reason="Changed", readiness_area="TECHNOLOGY")
    from tests.support.planning_helpers import plan_execution

    for row in tasks:
        plan_execution(task=row.task)
        task = work.transition_task(actor=author, task=row.task, target_status="IN_PROGRESS")
        work.transition_task(actor=author, task=task, target_status="DONE")
    cycle = bpm.transition(
        author, cycle, "adopt", evidence="Procedures delivered and staff trained", version=cycle.version
    )
    assert cycle.state == "MEASURE"


def test_priority_and_value_stream_validate_and_order(context):
    author, _, process, _ = context
    normal = start(author, process)
    normal = bpm.transition(author, normal, "cancel", evidence="Superseded", version=normal.version)
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            process,
            title="Urgent",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            priority="HIGH",
        )
    stream = m.ValueStream.objects.create(
        unit=process.unit,
        owner=author,
        title="Public value",
        beneficiaries="Citizens",
        expected_outcome="Faster service",
        description="Service flow",
    )
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            process,
            title="Unlinked",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            value_stream=stream,
        )
    stream.processes.add(process)
    critical = bpm.start(
        author,
        process,
        title="Critical",
        problem="x",
        expected_outcome="y",
        due_date=process.next_review,
        value_stream=stream,
        priority="CRITICAL",
        priority_reason="Critical public service impact",
    )
    assert critical.priority == "CRITICAL" and critical.state not in bpm.TERMINAL
    assert "alignment" not in bpm.design_snapshot(normal)
    assert "operational_readiness" not in bpm.design_snapshot(normal)
    stream.processes.remove(process)
    critical.refresh_from_db()
    # Removing a planning association must not destroy or prevent closing cycle history.
    bpm.transition(author, critical, "cancel", evidence="Reprioritized", version=critical.version)


def test_origin_permission_revocation_hides_copied_evidence(context, user_factory, client):
    author, _, process, _ = context
    origin = measure(context)
    cycle = bpm.start(
        author,
        process,
        title="Restricted observation",
        problem="Sensitive finding",
        expected_outcome="Outcome",
        due_date=process.next_review,
        origin_measurement=origin,
    )
    role = AccessRole.objects.create(code="PROCESS_ONLY", name="Process access")
    role.capabilities.add(*Capability.objects.filter(code__startswith="portfolio.processes."))
    viewer = user_factory(role=None)
    RoleAssignment.objects.create(user=viewer, role=role, unit=process.unit)
    assert not bpm.visible(viewer).filter(pk=cycle.pk).exists()
    with pytest.raises(PermissionDenied):
        bpm.transition(viewer, cycle, "cancel", evidence="Forbidden", version=cycle.version)
    client.force_login(viewer)
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert response.status_code == 200
    assert "Restricted observation" not in response.content.decode()
    assert "Sensitive finding" not in response.content.decode()


def test_value_stream_creation_context_and_priority_catalog(context, client):
    author, _, process, _ = context
    client.force_login(author)
    url = reverse("management:planning-value-create", args=["streams"]) + f"?process={process.pk}"
    response = client.get(url)
    assert response.context["form"].fields["processes"].disabled
    assert response.context["cancel_url"] == reverse("management:process-detail", args=[process.pk])
    response = client.post(
        url,
        {
            "title": "Accessible service",
            "description": "Flow",
            "expected_outcome": "Reduce waits",
            "beneficiaries": "Citizens",
            "owner": author.pk,
            "unit": process.unit_id,
        },
    )
    assert response.status_code == 302
    stream = m.ValueStream.objects.get(title="Accessible service")
    assert list(stream.processes.all()) == [process]
    bpm.start(
        author,
        process,
        title="Priority",
        problem="x",
        expected_outcome="y",
        due_date=process.next_review,
        priority="HIGH",
        priority_reason="Protect public service",
        value_stream=stream,
    )
    response = client.get(reverse("management:process-list"), {"focus": "priority", "lifecycle": ""})
    assert list(response.context["page"]) == [process]


def _linked(context, source_key="guiding-documents"):
    author, _, process, indicator = context
    process.workflow_keys = ["guiding-documents", "strategic-plan"]
    process.save()
    return m.IndicatorOperationalSource.objects.create(
        indicator=indicator, measure="CYCLE_MEDIAN", workflow_key=source_key, created_by=author
    )


def test_source_of_another_workflow_is_shown_and_not_silently_removed(context, client):
    author, _, _, indicator = context
    _linked(context)
    client.force_login(author)
    row = client.get(reverse("management:process-monitoring-detail", args=["strategic-plan"])).context[
        "institutional"
    ][0]
    assert row["other_workflow"] and row["source"] is None
    response = client.post(
        reverse("management:process-monitoring-indicator-source", args=["strategic-plan"]),
        {"indicator": indicator.pk, "measure": ""},
        follow=True,
    )
    assert m.IndicatorOperationalSource.objects.filter(indicator=indicator, workflow_key="guiding-documents")
    assert [(x.level, str(x)) for x in response.context["messages"]] == [
        (INFO, gettext("This indicator is prepared from another workflow; change it there."))
    ]


def test_choosing_a_measure_moves_the_source_to_this_workflow(context, client):
    author, _, _, indicator = context
    _linked(context)
    client.force_login(author)
    response = client.post(
        reverse("management:process-monitoring-indicator-source", args=["strategic-plan"]),
        {"indicator": indicator.pk, "measure": "CYCLE_MEDIAN"},
        follow=True,
    )
    assert m.IndicatorOperationalSource.objects.get(indicator=indicator).workflow_key == "strategic-plan"
    assert gettext("Operational source moved to this workflow.") in [
        str(x) for x in response.context["messages"]
    ]


def test_measurement_preparation_without_execution_access_ends_on_a_message(
    context, client, user_factory, unit, other_unit
):
    _, _, _, indicator = context
    _linked(context, "strategic-plan")
    manage = AccessRole.objects.create(code="IND_ONLY", name="Indicators only")
    manage.capabilities.add(*Capability.objects.exclude(code__startswith="governance.planning"))
    planning = AccessRole.objects.create(code="PLAN_ELSEWHERE", name="Planning elsewhere")
    planning.capabilities.add(*Capability.objects.filter(code__startswith="governance.planning"))
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=manage, unit=unit)
    RoleAssignment.objects.create(user=user, role=planning, unit=other_unit)
    client.force_login(user)
    page = client.get(reverse("management:process-monitoring-detail", args=["strategic-plan"]))
    assert page.status_code == 200
    assert page.context["institutional"][0]["can_measure"] is False
    response = client.post(
        reverse("management:process-monitoring-measurement-prepare", args=["strategic-plan"]),
        {"indicator": indicator.pk, "start": "2026-01-01", "end": "2026-01-31"},
        follow=True,
    )
    assert response.status_code == 200
    assert [(x.level, str(x)) for x in response.context["messages"]] == [
        (ERROR, gettext("You cannot read the executions this measurement is based on."))
    ]
    assert not m.IndicatorMeasurement.objects.filter(indicator=indicator).exists()


def test_process_page_offers_monitoring_for_supporting_workflows(context, client, user_factory, unit):
    author, _, process, _ = context
    process.workflow_keys = ["guiding-documents", "strategic-plan", "demand-solutions"]
    process.save()
    guiding = reverse("management:process-monitoring-detail", args=["guiding-documents"])
    strategic = reverse("management:process-monitoring-detail", args=["strategic-plan"])
    client.force_login(author)
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    html = response.content.decode()
    assert guiding in html and strategic in html
    rows = {r["key"]: r for r in response.context["supporting_workflows"]}
    assert rows["guiding-documents"]["instrumented"] and not rows["demand-solutions"]["instrumented"]
    role = AccessRole.objects.create(code="NO_PLANNING", name="No planning")
    role.capabilities.add(*Capability.objects.exclude(code__startswith="governance.planning"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    html = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert guiding in html and strategic not in html


@pytest.mark.locale("pt-br")
def test_monitoring_diagram_labels_are_in_the_reader_language(context, client):
    author, _, process, _ = context
    process.workflow_keys = ["guiding-documents"]
    process.save()
    client.force_login(author)
    page = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    xml = page.context["editor_config"]["xml"]
    assert 'name="Preparar fonte e conteúdo"' in xml
    assert 'id="Activity_prepare"' in xml  # overlays key on element ids, which stay unchanged
