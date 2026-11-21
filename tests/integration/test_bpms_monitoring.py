"""Execution monitoring of executable processes: the engine's projection and the monitoring pages."""

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.models import Notification, Role
from governance import models as m
from governance.services import bpms_engine as engine
from governance.services import process_execution as monitoring
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, run_jobs
from work import services as work
from work.models import Task

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

ERRORS = '<bpmn:error id="ERR-0901" errorCode="REFUSED" />'
ONE_TASK = definitions(
    chain(
        ("startEvent", "SE-0951"),
        ("userTask", "UT-0952", {"govtic__performer": "starter", "name": "Review"}),
        ("endEvent", "EE-0953"),
    )
)


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def open_task(instance):
    return Task.objects.get(
        source_type="governance.processtoken",
        source_object_id__in=[str(pk) for pk in instance.tokens.values_list("pk", flat=True)],
        status__in=["TODO", "IN_PROGRESS"],
    )


def execution(instance):
    return m.ProcessExecution.objects.get(
        subject_type="governance.processinstance", subject_id=str(instance.pk)
    )


def test_a_completed_instance_is_projected_with_its_stays_attempts_and_responsible(actors, process):
    owner, starter = actors
    deployment = adopt(actors, process, ONE_TASK)
    instance = begin(starter, process, business_key="CASE-7")
    task = open_task(instance)
    task.status, task.closed_at = "CANCELLED", timezone.now()  # a retry enters the task again
    task.save()
    run_jobs()
    engine.retry(owner, instance.incidents.get())
    run_jobs()
    work.transition_task(actor=starter, task=open_task(instance), action="done")
    run_jobs()

    key = f"itprocess:{process.pk}"
    observed = execution(instance)
    assert (observed.process_key, observed.subject_label, observed.unit_id) == (
        key,
        "CASE-7",
        process.unit_id,
    )
    assert (observed.state, observed.outcome, observed.coverage) == ("COMPLETED", "COMPLETED", "FULL")
    instance.refresh_from_db()
    assert (observed.started_at, observed.ended_at) == (instance.started_at, instance.ended_at)
    definition = observed.definition
    assert (definition.key, definition.catalog_version, definition.mapping_version) == (
        key,
        deployment.revision.semver,
        1,
    )
    assert definition.activities == [
        {"id": "UT-0952", "name": "Review", "type": "userTask", "element_id": "UT-0952"}
    ]
    stays = list(observed.occurrences.values_list("activity", "attempt", "responsible_id"))
    assert stays == [("UT-0952", 1, starter.pk), ("UT-0952", 2, starter.pk)]
    assert not observed.occurrences.filter(exited_at__isnull=True).exists()
    codes = list(observed.events.values_list("code", flat=True))
    assert codes == ["STARTED", "ENTERED", "LEFT", "ENTERED", "LEFT", "COMPLETED"]
    assert observed.events.filter(audit_event__isnull=True).count() == len(codes)
    assert observed.last_event_at == instance.ended_at
    # A second instance of the same deployment shares its definition.
    assert execution(begin(starter, process)).definition == definition


def test_failed_and_terminated_instances_are_cancelled_executions_with_their_outcome(actors, process):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            element("startEvent", "SE-0951")
            + element("parallelGateway", "GP-0954")
            + element("userTask", "UT-0955", govtic__performer="owner")
            + element("endEvent", "EE-0956", '<bpmn:errorEventDefinition id="ED_0956" errorRef="ERR-0901" />')
            + flow("SF-0957", "SE-0951", "GP-0954")
            + flow("SF-0958", "GP-0954", "UT-0955")
            + flow("SF-0959", "GP-0954", "EE-0956"),
            root=ERRORS,
        ),
    )
    failed = begin(owner, process)
    assert failed.state == "FAILED"
    observed = execution(failed)
    assert (observed.state, observed.outcome, observed.ended_at) == ("CANCELLED", "FAILED", failed.ended_at)
    assert observed.occurrences.get().exited_at == failed.tokens.get(element_id="UT-0955").left_at

    other = another(process, "BPX")
    adopt(actors, other, ONE_TASK)
    cancelled = begin(owner, other)
    engine.cancel(owner, cancelled, reason="Duplicate")
    observed = execution(cancelled)
    assert (observed.state, observed.outcome) == ("CANCELLED", "TERMINATED")
    assert list(observed.events.values_list("code", flat=True)) == [
        "STARTED",
        "ENTERED",
        "LEFT",
        "TERMINATED",
    ]
    assert not observed.occurrences.filter(exited_at__isnull=True).exists()


def test_test_runs_are_not_projected(actors, process):
    adopt(actors, process, ONE_TASK)
    instance = begin(actors[0], process, is_test=True)
    assert instance.is_test
    assert not m.ProcessExecution.objects.filter(subject_id=str(instance.pk)).exists()
    assert not m.ProcessDefinition.objects.filter(key=f"itprocess:{process.pk}").exists()


def test_a_projection_failure_does_not_stop_the_engine(actors, process, monkeypatch):
    adopt(actors, process, ONE_TASK)

    def broken(*args, **kwargs):
        raise RuntimeError("monitoring down")

    monkeypatch.setattr(m.ActivityOccurrence.objects, "create", broken)
    instance = begin(actors[0], process)
    work.transition_task(actor=actors[0], task=open_task(instance), action="done")
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    assert execution(instance).state == "COMPLETED"  # what did not fail was still written
    assert not execution(instance).occurrences.exists()
    assert execution(instance).coverage == "PARTIAL"


def test_missing_projection_is_rebuilt_idempotently_as_partial_history(actors, process, monkeypatch):
    from governance.services import bpms_projection as projection

    adopt(actors, process, ONE_TASK)
    with monkeypatch.context() as patcher:
        patcher.setattr(projection, "started", lambda instance: None)
        instance = begin(actors[0], process)
        work.transition_task(actor=actors[0], task=open_task(instance), action="done")
        run_jobs()
    assert not m.ProcessExecution.objects.filter(subject_id=str(instance.pk)).exists()
    assert projection.reconcile_instances() == {"repaired": 1, "failed": 0}
    observed = execution(instance)
    assert observed.state == "COMPLETED" and observed.coverage == "PARTIAL"
    assert observed.occurrences.count() == 1
    assert observed.events.count() == 4
    assert set(observed.events.values_list("ingestion", flat=True)) == {"BACKFILL"}
    latest = observed.last_event_at
    projection.reconcile_instance(instance.pk)
    observed.refresh_from_db()
    assert observed.events.count() == 4 and observed.last_event_at == latest


def test_late_projection_event_cannot_move_last_observation_backwards(actors, process):
    from governance.services import bpms_projection as projection

    adopt(actors, process, ONE_TASK)
    instance = begin(actors[0], process)
    observed = execution(instance)
    latest = observed.last_event_at
    projection._event(observed, "ENTERED", instance.started_at, activity="UT-0952", attempt=1)
    observed.refresh_from_db()
    assert observed.last_event_at == latest


def test_monitoring_pages_render_for_an_executable_process(client, actors, process):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    running = begin(starter, process, business_key="CASE-1")
    key = f"itprocess:{process.pk}"
    assert key in monitoring.readable_processes(owner)
    client.force_login(owner)

    page = client.get(reverse("management:process-monitoring-detail", args=[key]))
    assert page.status_code == 200
    html = page.content.decode()
    assert process.name in html and "Review" in html
    assert page.context["editor_config"]["overlays"] == {"UT-0952": 1}
    assert reverse("management:process-detail", args=[process.pk]) in html

    listing = client.get(reverse("management:process-execution-list", args=[key]), {"activity": "UT-0952"})
    assert listing.status_code == 200
    assert [row.subject_label for row in listing.context["page"]] == ["CASE-1"]

    detail = client.get(reverse("management:process-execution-detail", args=[execution(running).pk]))
    assert detail.status_code == 200
    html = detail.content.decode()
    assert "Entered Review" in html
    assert reverse("management:process-instance-detail", args=[running.pk]) in html
    assert not detail.context["can_correct"]

    overview = client.get(reverse("management:process-monitoring"))
    row = next(
        row for group in overview.context["groups"] for row in group["rows"] if row["entry"]["key"] == key
    )
    assert row["figures"]["running"] == 1 and row["mine"] and row["category"]["key"] == "executable"

    section = client.get(reverse("management:process-detail", args=[process.pk]))
    assert reverse("management:process-monitoring-detail", args=[key]) in section.content.decode()

    assert (
        client.get(reverse("management:process-monitoring-detail", args=["itprocess:nothing"])).status_code
        == 404
    )


def test_a_reader_outside_the_process_unit_cannot_monitor_it(
    client, actors, process, user_factory, unit, other_unit
):
    """A process reviewer of a sibling unit reads neither the process's monitoring nor its executions."""
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment

    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    OrganizationUnit.objects.filter(pk__in=[unit.pk, other_unit.pk]).update(parent=root)
    adopt(actors, process, ONE_TASK)
    observed = execution(begin(actors[0], process))
    key = f"itprocess:{process.pk}"
    role = AccessRole.objects.create(code="PROC_REVIEW", name="Process review")
    role.capabilities.add(
        *Capability.objects.filter(code__in=[CapabilityCode.PROCESSES_REVIEW, "portfolio.processes.read"])
    )
    reviewer, outsider = user_factory(role=None), user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
    RoleAssignment.objects.create(user=outsider, role=role, unit=other_unit)
    pages = (
        reverse("management:process-monitoring-detail", args=[key]),
        reverse("management:process-execution-detail", args=[observed.pk]),
    )
    client.force_login(reviewer)
    assert [client.get(page).status_code for page in pages] == [200, 200]
    assert key not in monitoring.readable_processes(outsider)
    client.force_login(outsider)
    assert [client.get(page).status_code for page in pages] == [403, 404]


def test_targets_alert_the_assignee_and_escalate_to_the_owner(actors, process, user_factory):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    key = f"itprocess:{process.pk}"
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    with pytest.raises(ValidationError):  # only the deployment's stays take targets
        monitoring.set_targets(manager, key, {"EE-0953": 2})
    monitoring.set_targets(manager, key, {"UT-0952": 2})
    assert monitoring.targets(key) == {"UT-0952": 2}
    begin(starter, process)
    alerts = Notification.objects.filter(dedup_key__startswith="process-overdue:")
    now = timezone.now()

    assert monitoring.alert_overdue(now=now + timedelta(days=3))["sent"] == 1
    assert alerts.get().recipient == starter
    second = monitoring.alert_overdue(now=now + timedelta(days=10))
    assert second == {"sent": 2, "updated": 0, "settled": 0}
    summary = alerts.get(recipient=owner)
    assert summary.read_at is None
    assert process.name in summary.title and key in summary.link
    assert monitoring.owner_for(key, process.unit_id) == owner.pk
    # Repeating alert_overdue keeps the owner summary unread; completing the task settles it.
    assert monitoring.alert_overdue(now=now + timedelta(days=10)) == {"sent": 0, "updated": 0, "settled": 0}
    summary.refresh_from_db()
    assert summary.read_at is None
    work.transition_task(actor=starter, task=open_task(process.instances.get()), action="done")
    run_jobs()
    assert monitoring.alert_overdue(now=now + timedelta(days=10))["settled"] == 3
    summary.refresh_from_db()
    assert summary.read_at is not None


def test_no_late_work_alerts_while_the_processes_module_is_off(actors, process, user_factory):
    """The daily job is skipped like the bpms.* jobs: its alerts would link to pages that answer 403 (G15)."""
    from unittest.mock import patch

    from core.models import ModuleConfiguration
    from governance.jobs import process_monitoring_alerts

    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    monitoring.set_targets(
        user_factory(role=Role.GOVERNANCE_MANAGER), f"itprocess:{process.pk}", {"UT-0952": 2}
    )
    begin(starter, process)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    later = timezone.now() + timedelta(days=10)
    with patch("django.utils.timezone.now", return_value=later):
        assert process_monitoring_alerts({}) == {"skipped": "processes module disabled"}
    assert not Notification.objects.filter(dedup_key__startswith="process-overdue:").exists()


def test_the_owner_panel_includes_the_executable_process(actors, process):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    instance = begin(starter, process)
    work.transition_task(actor=starter, task=open_task(instance), action="done")
    run_jobs()
    key = f"itprocess:{process.pk}"
    today = timezone.localdate()
    assert monitoring.panel(owner, today - timedelta(days=1), today)[key]["completed"] == 1
    assert monitoring.owners(owner)[key] == {owner.pk}


def test_maintenance_ignores_executable_processes(actors, process):
    adopt(actors, process, ONE_TASK)
    instance = begin(actors[0], process)
    observed = execution(instance)
    monitoring.reconcile()  # loops only over the instrumented workflows' records
    monitoring.rebuild(observed)  # nothing to replay: the engine wrote it
    observed.refresh_from_db()
    assert (observed.state, observed.divergence, observed.needs_rebuild) == ("RUNNING", "", False)
    assert observed.occurrences.count() == 1 and observed.events.count() == 2


def test_open_incidents_of_real_runs_make_an_executable_process_need_attention(client, actors, process):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    real, test = begin(starter, process, business_key="CASE-1"), begin(starter, process, is_test=True)
    key = f"itprocess:{process.pk}"
    client.force_login(owner)

    def overview():
        page = client.get(reverse("management:process-monitoring"))
        return page, next(
            row for group in page.context["groups"] for row in group["rows"] if row["entry"]["key"] == key
        )

    page, row = overview()
    assert (row["health"], row["figures"]["open_incidents"]) == ("ok", 0)
    for instance in (real, test):  # a person cancels its task: an incident holds the instance
        task = open_task(instance)
        task.status, task.closed_at = "CANCELLED", timezone.now()
        task.save()
    run_jobs()
    page, row = overview()  # the test run's incident is not counted
    assert (row["health"], row["figures"]["open_incidents"]) == ("attention", 1)
    link = f"{reverse('management:process-instance-list')}?process={process.pk}&incident=open&test=real"
    html = page.content.decode()
    assert (
        f'<a class="ui-badge ui-tone-danger" href="{escape(link)}' in html and ">1 open incident</a>" in html
    )
    # The link lists what the badge counts: the real run, not the test run with an incident of its own.
    assert [row.pk for row in client.get(link).context["page"]] == [real.pk]


def test_a_suspended_instance_is_not_late_while_suspended(actors, process, user_factory):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    key = f"itprocess:{process.pk}"
    monitoring.set_targets(user_factory(role=Role.GOVERNANCE_MANAGER), key, {"UT-0952": 2})
    instance = begin(starter, process)
    engine.suspend(owner, instance, reason="Supplier strike")
    later = timezone.now() + timedelta(days=3)
    assert monitoring.alert_overdue(now=later)["sent"] == 0
    engine.resume(owner, instance, reason="Strike over")
    assert monitoring.alert_overdue(now=later)["sent"] == 1  # its time counts again, the pause included


def test_reconcile_instances_does_not_rescan_caught_up_partial_history_unless_progress_lags(
    actors, process, monkeypatch
):
    from governance.services import bpms_projection as projection

    adopt(actors, process, ONE_TASK)
    with monkeypatch.context() as patcher:
        patcher.setattr(projection, "started", lambda instance: None)
        instance = begin(actors[0], process, business_key="CASE-ONCE")
    assert projection.reconcile_instances() == {"repaired": 1, "failed": 0}
    assert projection.reconcile_instances() == {"repaired": 0, "failed": 0}

    with monkeypatch.context() as patcher:
        patcher.setattr(
            m.ProcessEvent.objects,
            "create",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("event write failed")),
        )
        work.transition_task(actor=actors[0], task=open_task(instance), action="done")
        run_jobs()
    assert execution(instance).state != "COMPLETED"
    assert projection.reconcile_instances() == {"repaired": 1, "failed": 0}
    assert execution(instance).state == "COMPLETED"
    assert projection.reconcile_instances() == {"repaired": 0, "failed": 0}


def test_projection_fallback_database_error_stays_isolated_in_its_own_savepoint(actors, process, monkeypatch):
    from django.db import DatabaseError, connection

    adopt(actors, process, ONE_TASK)
    instance = begin(actors[0], process, business_key="CASE-DB-SAFE")
    original_filter = m.ProcessExecution.objects.filter

    calls = []

    def broken_update(*args, **kwargs):
        calls.append(True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM nonexistent_projection_table")
        raise DatabaseError("unreachable")

    class BrokenQuerySet:
        def update(self, *args, **kwargs):
            return broken_update(*args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(
            m.ProcessEvent.objects,
            "create",
            lambda *args, **kwargs: (_ for _ in ()).throw(DatabaseError("event write failed")),
        )
        patcher.setattr(
            m.ProcessExecution.objects,
            "filter",
            lambda *args, **kwargs: (
                BrokenQuerySet()
                if kwargs.get("subject_id") == str(instance.pk)
                else original_filter(*args, **kwargs)
            ),
        )
        work.transition_task(actor=actors[0], task=open_task(instance), action="done")
        run_jobs()
        assert not connection.needs_rollback
    assert calls
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"


def test_executable_monitoring_redacts_references_for_non_operators(client, actors, process, user_factory):
    from tests.support.access_tokens import mcp_key, rpc

    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    instance = begin(starter, process, business_key="CONFIDENTIAL-CASE-42")
    observed = execution(instance)
    key = f"itprocess:{process.pk}"

    reader = user_factory(role=Role.VIEWER, unit=process.unit)
    client.force_login(reader)
    html_list = client.get(reverse("management:process-execution-list", args=[key]))
    assert "CONFIDENTIAL-CASE-42" not in html_list.content.decode()
    assert [row.subject_label for row in html_list.context["page"]][0].startswith(f"{process.code} · ")
    oracle = client.get(reverse("management:process-execution-list", args=[key]), {"q": "CONFIDENTIAL"})
    assert list(oracle.context["page"]) == []
    html_detail = client.get(reverse("management:process-execution-detail", args=[observed.pk]))
    assert "CONFIDENTIAL-CASE-42" not in html_detail.content.decode()

    api_list = client.get(f"/api/v1/portfolio/processes/monitoring/{key}/executions/")
    assert api_list.status_code == 200 and "CONFIDENTIAL-CASE-42" not in api_list.text
    assert (
        client.get(f"/api/v1/portfolio/processes/monitoring/{key}/executions/", {"q": "CONFIDENTIAL"}).json()[
            "results"
        ]
        == []
    )
    api_detail = client.get(f"/api/v1/portfolio/processes/executions/{observed.pk}/")
    assert api_detail.status_code == 200 and "CONFIDENTIAL-CASE-42" not in api_detail.text

    _, raw = mcp_key(reader)
    mcp_result = rpc(
        client,
        raw,
        "tools/call",
        {"name": "get", "arguments": {"path": f"portfolio/processes/executions/{observed.pk}"}},
    ).json()["result"]
    assert not mcp_result["isError"] and "CONFIDENTIAL-CASE-42" not in str(mcp_result)

    client.force_login(owner)
    assert client.get(f"/api/v1/portfolio/processes/executions/{observed.pk}/").json()["record"] == (
        "CONFIDENTIAL-CASE-42"
    )


def test_second_overdue_episode_with_same_counts_reopens_settled_owner_summary(actors, process, user_factory):
    owner, starter = actors
    adopt(actors, process, ONE_TASK)
    key = f"itprocess:{process.pk}"
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    monitoring.set_targets(manager, key, {"UT-0952": 2})

    now = timezone.now()
    inst1 = begin(starter, process, business_key="EP-1")
    first = monitoring.alert_overdue(now=now + timedelta(days=10))
    assert first == {"sent": 2, "updated": 0, "settled": 0}
    summary = Notification.objects.get(dedup_key=f"process-overdue:owner:{key}:{owner.pk}")
    assert summary.read_at is None

    work.transition_task(actor=starter, task=open_task(inst1), action="done")
    run_jobs()
    assert monitoring.alert_overdue(now=now + timedelta(days=10)) == {"sent": 0, "updated": 0, "settled": 2}
    summary.refresh_from_db()
    assert summary.read_at is not None

    # A second overdue episode with the exact same counts (1 late, 1 >= 7d) re-opens the owner summary.
    inst2 = begin(starter, process, business_key="EP-2")
    m.ActivityOccurrence.objects.filter(execution=execution(inst2)).update(entered_at=now)
    second = monitoring.alert_overdue(now=now + timedelta(days=10))
    assert second == {"sent": 1, "updated": 1, "settled": 0}
    summary.refresh_from_db()
    assert summary.read_at is None
    assert monitoring.alert_overdue(now=now + timedelta(days=10)) == {"sent": 0, "updated": 0, "settled": 0}
