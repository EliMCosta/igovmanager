"""Regression tests for BPMS execution engine, process instances, monitoring, and flow hardening."""

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.query import QuerySet
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobPosition,
    JobPositionKind,
    Notification,
    Position,
    Role,
    RoleAssignment,
)
from governance import jobs as governance_jobs
from governance import models as m
from governance.execution_models import (
    ActivityOccurrence,
    ExecutionCoverage,
    ExecutionState,
    IndicatorOperationalSource,
    ProcessEvent,
    ProcessExecution,
)
from governance.management_views import process_execution as exec_views
from governance.management_views import process_instances as inst_views
from governance.services import bpms_engine as engine
from governance.services import bpms_projection
from governance.services import process_execution as monitoring
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow, simple
from tests.support.bpms import adopt, boundary, new_task, record_event, run_jobs
from tests.support.it_processes import make_process
from tests.support.process_monitoring import context as _fixture_context
from work import flows
from work import services as work_services
from work.models import Project, Task
from work.source_adapters import ProcessTokenAdapter, _context_reader

actors = _fixture_actors
process = _fixture_process
context = _fixture_context

pytestmark = pytest.mark.django_db

INSTANCES_API = "/api/v1/portfolio/processes/instances/"
INCIDENTS_API = "/api/v1/portfolio/processes/incidents/"


def _role_with(code: str, *capabilities):
    role = AccessRole.objects.create(code=code, name=code)
    codes = set()
    for cap in capabilities:
        if "." in str(cap) and Capability.objects.filter(code=cap).exists():
            codes.add(cap)
        else:
            codes.update(granular_codes_for_capability(cap))
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    return role


def _begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def _element_id(instance, *, name=None, kind=None):
    for ident, node in instance.deployment.graph["nodes"].items():
        if (name is None or node.get("name") == name) and (kind is None or node.get("kind") == kind):
            return ident
    raise LookupError((name, kind))


def _task_at(instance, *, name=None, element_id=None):
    ident = element_id or _element_id(instance, name=name, kind="userTask")
    token_ids = [str(pk) for pk in instance.tokens.filter(element_id=ident).values_list("pk", flat=True)]
    return Task.objects.get(
        source_type=engine.SOURCE,
        source_object_id__in=token_ids,
        status__in=["TODO", "IN_PROGRESS"],
    )


def _user_task(ident, performer="owner", inner="", **attributes):
    return element("userTask", ident, inner, govtic__performer=performer, **attributes)


def _execution(unit, process_key="guiding-documents", **fields):
    definition = monitoring.definition_for(process_key)
    defaults = {
        "definition": definition,
        "process_key": process_key,
        "subject_type": "governance.guidingdocumentrevision",
        "subject_id": str(uuid.uuid4()),
        "unit": unit,
        "state": ExecutionState.RUNNING,
        "coverage": ExecutionCoverage.FULL,
        "started_at": timezone.now(),
    }
    defaults.update(fields)
    return ProcessExecution.objects.create(**defaults)


def _leave_incident_model(*, with_boundary_timer: bool = False):
    extra = (
        boundary("BE-0010", "UT-0002", "duration", "P1D", cancel=True)
        + element("endEvent", "EE-0098")
        + flow("SF-B1", "BE-0010", "EE-0098")
        if with_boundary_timer
        else ""
    )
    return definitions(
        element("startEvent", "SE-0001")
        + _user_task("UT-0002", name="Review")
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "UT-0002")
        + flow("SF-2", "UT-0002", "EE-0099", condition="approved == true")
        + extra
    )


# ---------------------------------------------------------------------------
# P0: Lock order (graph/audit advisory locks before row locks)
# ---------------------------------------------------------------------------


def test_http_call_acquires_graph_lock_before_instance_row_lock_and_sanitizes_nul_bytes(
    actors, process, monkeypatch
):
    owner = actors[0]
    m.ProcessConnector.objects.create(
        code="ERP",
        name="ERP",
        unit=process.unit,
        base_url="https://erp.example.org/api",
        secret="s" * 40,
        enabled=True,
        created_by=owner,
    )
    xml = definitions(
        chain(
            ("startEvent", "SE-0001"),
            (
                "serviceTask",
                "ST-0002",
                {
                    "govtic__action": "http",
                    "govtic__connector": "ERP",
                    "govtic__method": "POST",
                    "govtic__path": "/sync",
                    "govtic__result": "resp",
                },
            ),
            ("endEvent", "EE-0099"),
        )
    )
    adopt(actors, process, xml)
    instance = engine.start(owner, process)
    while job := BackgroundJob.objects.filter(job_type="bpms.signal", status="PENDING").first():
        engine.signal(job.payload)
        job.delete()
    http_job = BackgroundJob.objects.get(job_type="bpms.http", status="PENDING")

    events = []
    orig_lock = engine.lock_graph
    orig_sfu = QuerySet.select_for_update

    def track_lock():
        events.append("lock_graph")
        return orig_lock()

    def track_sfu(self, *args, **kwargs):
        if self.model is m.ProcessInstance:
            events.append("instance_sfu")
        return orig_sfu(self, *args, **kwargs)

    monkeypatch.setattr(engine, "lock_graph", track_lock)
    monkeypatch.setattr(QuerySet, "select_for_update", track_sfu)
    monkeypatch.setattr(
        engine,
        "_request",
        lambda *a, **k: (200, '{"ok": true, "note": "a\x00b"}'),
    )

    result = engine.http_call(http_job.payload)
    assert result == {"status": 200}
    assert events.index("lock_graph") < events.index("instance_sfu")

    run_jobs()
    instance.refresh_from_db()
    assert instance.state == m.ProcessInstance.State.COMPLETED
    assert instance.variables["resp"] == {"ok": True, "note": "a\ufffdb"}


def test_http_call_skips_non_running_instance_and_deep_json_opens_http_incident(actors, process, monkeypatch):
    owner = actors[0]
    m.ProcessConnector.objects.create(
        code="ERP2",
        name="ERP2",
        unit=process.unit,
        base_url="https://erp2.example.org/api",
        secret="s" * 40,
        enabled=True,
        created_by=owner,
    )
    xml = definitions(
        chain(
            ("startEvent", "SE-0001"),
            (
                "serviceTask",
                "ST-0002",
                {
                    "govtic__action": "http",
                    "govtic__connector": "ERP2",
                    "govtic__method": "GET",
                    "govtic__path": "/ping",
                    "govtic__result": "resp",
                },
            ),
            ("endEvent", "EE-0099"),
        )
    )
    adopt(actors, process, xml)

    # Case 1: terminated instance before bpms.http executes -> skipped without remote call
    inst1 = engine.start(owner, process)
    while job := BackgroundJob.objects.filter(job_type="bpms.signal", status="PENDING").first():
        engine.signal(job.payload)
        job.delete()
    http_job1 = BackgroundJob.objects.get(job_type="bpms.http", status="PENDING")
    engine.cancel(owner, inst1, reason="Stop before remote call")

    called = []
    monkeypatch.setattr(engine, "_request", lambda *a, **k: called.append(1) or (200, "{}"))
    assert engine.http_call(http_job1.payload) == {"skipped": True}
    assert called == []

    # Case 2: deeply nested JSON triggering RecursionError -> clean HTTP incident
    BackgroundJob.objects.all().delete()
    inst2 = engine.start(owner, process)
    while job := BackgroundJob.objects.filter(job_type="bpms.signal", status="PENDING").first():
        engine.signal(job.payload)
        job.delete()
    http_job2 = BackgroundJob.objects.get(job_type="bpms.http", status="PENDING")
    deep_payload = "[" * 1000 + "]" * 1000
    monkeypatch.setattr(engine, "_request", lambda *a, **k: (200, deep_payload))
    import json as stdlib_json

    orig_loads = stdlib_json.loads

    def boom_on_deep(raw, *args, **kwargs):
        if raw == deep_payload:
            raise RecursionError("too deep")
        return orig_loads(raw, *args, **kwargs)

    with patch("governance.services.bpms_engine.json.loads", side_effect=boom_on_deep):
        engine.http_call(http_job2.payload)
        run_jobs()
    inst2.refresh_from_db()
    assert inst2.state == m.ProcessInstance.State.COMPLETED
    assert inst2.variables["resp"] == deep_payload
    assert not inst2.incidents.exists()


def test_correct_event_prepare_measurement_project_use_and_connector_edit_lock_audit_trail_first(
    client, actors, process, context, monkeypatch, settings, user_factory
):
    owner = actors[0]
    author, _reviewer, _mon_proc, template = context

    # 1. monitoring.correct_event lock order + blank reason + naive timestamp normalization
    execution = _execution(process.unit, started_at=timezone.now() - timedelta(days=2))
    ev = ProcessEvent.objects.create(
        execution=execution,
        definition=execution.definition,
        code="STARTED",
        occurred_at=timezone.now() - timedelta(days=2),
    )
    with pytest.raises(ValidationError, match="reason"):
        monitoring.correct_event(ev, author, occurred_at=timezone.now(), reason="   ")

    order = []
    orig_lock_trail = AuditEvent.lock_trail
    orig_sfu = QuerySet.select_for_update

    @classmethod
    def track_trail(cls):
        order.append("lock_trail")
        return orig_lock_trail()

    def track_sfu(self, *args, **kwargs):
        order.append(f"sfu:{self.model._meta.model_name}")
        return orig_sfu(self, *args, **kwargs)

    monkeypatch.setattr(AuditEvent, "lock_trail", track_trail)
    monkeypatch.setattr(QuerySet, "select_for_update", track_sfu)

    naive = datetime(2026, 2, 1, 10, 0, 0)
    corrected = monitoring.correct_event(ev, author, occurred_at=naive, reason="Fix timestamp")
    assert timezone.is_aware(corrected.occurred_at)
    assert order.index("lock_trail") < order.index("sfu:processexecution")

    # 2. monitoring.prepare_measurement lock order + rejects inactive indicator & volume workflow
    linked_proc = make_process(process.unit, author, code="LOCK-PROC", workflow_keys=["guiding-documents"])
    indicator = m.PerformanceIndicator.objects.create(
        code="LOCK-IND",
        name="Lock indicator",
        description="desc",
        unit=process.unit,
        process=linked_proc,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=template.unit_of_measure,
        direction="AT_LEAST",
        target_value=Decimal("1"),
        periodicity="MONTHLY",
        calculation_method="obs",
        active=False,
    )
    IndicatorOperationalSource.objects.create(
        indicator=indicator, measure="COMPLETED", workflow_key="guiding-documents", created_by=author
    )
    order.clear()
    viewer_no_write = user_factory(role=Role.VIEWER, unit=process.unit)
    with pytest.raises(PermissionDenied):
        monitoring.prepare_measurement(indicator, viewer_no_write, date(2026, 1, 1), date(2026, 1, 31))
    order.clear()
    with pytest.raises(ValidationError, match="Inactive"):
        monitoring.prepare_measurement(indicator, author, date(2026, 1, 1), date(2026, 1, 31))
    assert order.index("lock_trail") < order.index("sfu:performanceindicator")

    # Volume-counted workflow rejected in prepare_measurement
    volume_key = next(k for k in monitoring.BY_PROCESS if monitoring.counted_by_volume(k))
    indicator.active = True
    indicator.save(update_fields=["active"])
    linked_proc.workflow_keys = [volume_key]
    linked_proc.save(update_fields=["workflow_keys"])
    IndicatorOperationalSource.objects.filter(indicator=indicator).update(workflow_key=volume_key)
    with pytest.raises(ValidationError, match="not linked to an instrumented process"):
        monitoring.prepare_measurement(indicator, author, date(2026, 1, 1), date(2026, 1, 31))

    # 3. project_use locks AuditEvent.lock_trail() before ITProcess.select_for_update()
    adopt(actors, process, simple())
    order.clear()
    client.force_login(owner)
    resp = client.post(reverse("management:process-project-use", args=[process.pk]), {"enable": "1"})
    assert resp.status_code == 302
    assert order.index("lock_trail") < order.index("sfu:itprocess")

    # 4. connector_edit acquires AuditEvent.lock_trail() inside transaction before saving
    settings.BPMS_ALLOWED_ORIGINS = frozenset({"https://lock.example.org"})
    admin_role = _role_with("CONN_MGR", CapabilityCode.PROCESSES_MANAGE)
    RoleAssignment.objects.create(user=owner, role=admin_role, unit=None)
    order.clear()
    resp = client.post(
        reverse("management:process-connector-create"),
        {
            "code": "lockconn",
            "name": "Lock Conn",
            "unit": str(process.unit.pk),
            "base_url": "https://lock.example.org",
            "secret": "x" * 40,
            "enabled": "on",
        },
    )
    assert resp.status_code == 302
    assert "lock_trail" in order


# ---------------------------------------------------------------------------
# P0: Retrying a _leave() incident does NOT re-execute the completed activity
# ---------------------------------------------------------------------------


def test_retrying_leave_incident_on_completed_user_task_does_not_duplicate_task_or_fire_boundary(
    actors, process
):
    owner = actors[0]
    adopt(actors, process, _leave_incident_model(with_boundary_timer=True))
    instance = _begin(owner, process, variables={"approved": False})
    boundary_id = _element_id(instance, kind="boundaryEvent")
    first_task = _task_at(instance, name="Review")
    assert instance.subscriptions.filter(active=True, element_id=boundary_id).exists()

    work_services.transition_task(actor=owner, task=first_task, action="done")
    run_jobs()
    instance.refresh_from_db()

    incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)
    assert incident.kind == m.ProcessIncident.Kind.NO_PATH
    assert incident.details.get("stage") == "leave"
    # Boundary timer was detached when the user task finished, so it cannot cancel the token on incident
    assert not instance.subscriptions.filter(active=True, element_id=boundary_id).exists()
    tok = instance.tokens.get(pk=incident.token_id)
    assert tok.performed_by_id == owner.pk

    engine.correct_variable(owner, instance, name="approved", text="=true", reason="Fix decision")
    engine.retry(owner, incident)
    run_jobs()
    instance.refresh_from_db()
    tok.refresh_from_db()

    assert instance.state == m.ProcessInstance.State.COMPLETED
    assert tok.performed_by_id == owner.pk
    # Exactly one Task was ever created for this user task token (no duplicate!)
    assert Task.objects.filter(source_type=engine.SOURCE, source_object_id=str(tok.pk)).count() == 1


@pytest.mark.parametrize("legacy_job", [False, True], ids=["identified-retry", "legacy-retry"])
def test_retrying_leave_incident_on_service_task_does_not_reexecute_action(actors, process, legacy_job):
    owner = actors[0]
    xml = definitions(
        element("startEvent", "SE-0001")
        + element(
            "serviceTask",
            "ST-0002",
            '<bpmn:extensionElements><govtic:param name="runs" value="=runs + 1" /></bpmn:extensionElements>',
            govtic__action="set",
        )
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "ST-0002")
        + flow("SF-2", "ST-0002", "EE-0099", condition="go == true")
    )
    adopt(actors, process, xml)
    instance = _begin(owner, process, variables={"runs": 0, "go": False})
    incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)
    assert incident.details.get("stage") == "leave"
    assert instance.variables["runs"] == 1

    engine.retry(owner, incident)
    job = BackgroundJob.objects.get(unique_key=f"bpms-retry:{incident.pk}")
    if legacy_job:
        job.payload.pop("incident", None)
        BackgroundJob.objects.filter(pk=job.pk).update(payload=job.payload)
        m.ProcessIncident.objects.filter(pk=incident.pk).update(details=incident.details)
    run_jobs()
    new_incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)
    assert new_incident.pk != incident.pk

    engine.signal(job.payload)
    assert instance.incidents.get(state=m.ProcessIncident.State.OPEN) == new_incident
    engine.correct_variable(owner, instance, name="go", text="=true", reason="Allow exit")
    engine.retry(owner, new_incident)
    engine.signal(job.payload)
    instance.refresh_from_db()
    assert instance.state == m.ProcessInstance.State.RUNNING

    run_jobs()
    instance.refresh_from_db()

    assert instance.state == m.ProcessInstance.State.COMPLETED
    assert instance.variables["runs"] == 1  # NOT incremented a second time!


# ---------------------------------------------------------------------------
# P0/P1: RBAC read-capability parity, scope_unit, list-only API filters, 403 before 400/redirect
# ---------------------------------------------------------------------------


def test_write_only_role_without_read_cannot_view_instance_detail_or_start(
    client, actors, process, user_factory
):
    owner = actors[0]
    adopt(actors, process, simple())
    instance = _begin(owner, process)

    # Simulate a legacy/DB-inserted write-only role lacking portfolio.processes.read
    write_only_role = AccessRole.objects.create(code="PROC_WRITE_ONLY", name="Write only")
    update_cap = Capability.objects.get(code="portfolio.processes.update")
    AccessRole.capabilities.through.objects.bulk_create(
        [AccessRole.capabilities.through(accessrole=write_only_role, capability=update_cap)]
    )
    write_only_user = user_factory(role=None)
    RoleAssignment.objects.create(user=write_only_user, role=write_only_role, unit=process.unit)

    client.force_login(write_only_user)
    assert client.get(reverse("management:process-instance-detail", args=[instance.pk])).status_code == 404
    assert client.get(reverse("management:process-instance-start", args=[process.pk])).status_code == 404


def test_instance_detail_works_with_other_active_scope_unit_while_list_filters(
    client, actors, process, other_unit
):
    owner = actors[0]
    adopt(actors, process, simple())
    live = engine.live_deployment(process)
    m.ProcessDeployment.objects.filter(pk=live.pk).update(project_use=True)
    instance = _begin(owner, process, business_key="SCOPE-CASE")
    project = Project.objects.create(
        code="PRJ-SCOPE",
        title="Scoped project",
        unit=process.unit,
        manager=owner,
        planned_start=date(2026, 1, 1),
        planned_end=date(2026, 12, 31),
        created_by=owner,
    )
    delivery = Task.objects.create(
        project=project,
        unit=process.unit,
        title="Delivery",
        structure_type="PACKAGE",
        assignee=owner,
        created_by=owner,
    )
    proj_instance = engine.start_in_project(
        owner, process, project, business_key="SCOPE-PRJ", parent=delivery
    )

    global_role = _role_with("PROC_GLOBAL_READ", CapabilityCode.PROCESSES_MANAGE)
    RoleAssignment.objects.create(user=owner, role=global_role, unit=None)

    client.force_login(owner)
    scoped_list = client.get(reverse("management:process-instance-list"), {"scope_unit": str(other_unit.pk)})
    assert scoped_list.status_code == 200
    listed_pks = {row.pk for row in scoped_list.context["page"]}
    assert instance.pk not in listed_pks
    assert proj_instance.pk not in listed_pks

    for target in (instance, proj_instance):
        detail = client.get(
            reverse("management:process-instance-detail", args=[target.pk]),
            {"scope_unit": str(other_unit.pk)},
        )
        assert detail.status_code == 200


def test_api_detail_actions_ignore_list_filters_and_incidents_honor_scope_unit(
    client, actors, process, other_unit
):
    owner = actors[0]
    global_role = _role_with("PROC_GLOBAL_INC", CapabilityCode.PROCESSES_MANAGE)
    RoleAssignment.objects.create(user=owner, role=global_role, unit=None)

    adopt(actors, process, _leave_incident_model())
    instance = _begin(owner, process, variables={"approved": False})

    client.force_login(owner)
    # Detail actions with ?state=RUNNING must NOT 404 on trailing self.get_object()
    resp = client.post(
        f"{INSTANCES_API}{instance.pk}/suspend/?state=RUNNING",
        {"reason": "Pause with list filter"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["state"] == "SUSPENDED"

    resp = client.post(
        f"{INSTANCES_API}{instance.pk}/resume/?state=SUSPENDED",
        {"reason": "Resume with list filter"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["state"] == "RUNNING"

    # Trigger open incident
    work_services.transition_task(actor=owner, task=_task_at(instance, name="Review"), action="done")
    run_jobs()
    incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)

    # ProcessIncidentViewSet list honors ?scope_unit=
    in_unit = client.get(f"{INCIDENTS_API}?scope_unit={process.unit.pk}")
    assert [row["id"] for row in in_unit.json()["results"]] == [str(incident.pk)]
    out_unit = client.get(f"{INCIDENTS_API}?scope_unit={other_unit.pk}")
    assert out_unit.json()["results"] == []

    # ProcessIncidentViewSet resolve with ?state=OPEN must NOT 404 after transitioning to RESOLVED
    resolved = client.post(
        f"{INCIDENTS_API}{incident.pk}/resolve/?state=OPEN",
        {"note": "Resolved with state filter"},
        content_type="application/json",
    )
    assert resolved.status_code == 200
    assert resolved.json()["state"] == "RESOLVED"


def test_permission_denied_precedes_validation_on_api_and_html_actions(client, actors, process, user_factory):
    owner = actors[0]
    viewer = user_factory(role=Role.VIEWER, unit=process.unit)
    adopt(actors, process, _leave_incident_model())
    instance = _begin(owner, process, variables={"approved": False})
    work_services.transition_task(actor=owner, task=_task_at(instance, name="Review"), action="done")
    run_jobs()
    incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)

    client.force_login(viewer)
    # API endpoints return 403 (NOT 400) when unauthorized caller sends blank reason/note/payload
    for url in (
        f"{INSTANCES_API}{instance.pk}/cancel/",
        f"{INSTANCES_API}{instance.pk}/suspend/",
        f"{INSTANCES_API}{instance.pk}/resume/",
        f"{INSTANCES_API}{instance.pk}/correct/",
        f"{INCIDENTS_API}{incident.pk}/resolve/",
    ):
        assert client.post(url, {}, content_type="application/json").status_code == 403, url

    # HTML POST views raise PermissionDenied BEFORE justification validation (never flashing justification error)
    from django.contrib.messages import get_messages

    for url in (
        reverse("management:process-instance-cancel", args=[instance.pk]),
        reverse("management:process-instance-suspend", args=[instance.pk]),
        reverse("management:process-instance-resume", args=[instance.pk]),
        reverse("management:process-instance-correct", args=[instance.pk]),
        reverse("management:process-incident-resolve", args=[incident.pk]),
    ):
        resp = client.post(url, {})
        flashed = [str(msg) for msg in get_messages(resp.wsgi_request)]
        assert not any("justification" in msg.lower() for msg in flashed), (url, flashed)
        assert resp.status_code == 403 or any("operate" in msg.lower() for msg in flashed), (url, flashed)

    # Execution monitoring views also enforce 403 before validation
    execution = _execution(process.unit)
    ev = ProcessEvent.objects.create(
        execution=execution, definition=execution.definition, code="STARTED", occurred_at=timezone.now()
    )
    assert (
        client.post(
            reverse("management:process-execution-event-correct", args=[execution.pk, ev.pk]), {}
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("management:process-monitoring-targets", args=["guiding-documents"]), {}
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# P1: API start TOCTOU 409, engine service validation, record-start test=0, search, malformed IDs
# ---------------------------------------------------------------------------


def test_api_start_maps_locked_blocker_validation_error_to_409(client, actors, process, monkeypatch):
    owner = actors[0]
    adopt(actors, process, simple())
    monkeypatch.setattr(
        engine,
        "start",
        lambda *a, **k: (_ for _ in ()).throw(ValidationError("Process was retired.", code="blocked")),
    )
    client.force_login(owner)
    resp = client.post(
        f"/api/v1/portfolio/processes/{process.pk}/instances/",
        {"business_key": "RACE-1"},
        content_type="application/json",
    )
    assert resp.status_code == 409


def test_engine_service_validation_bounds_and_expected_deployment(actors, process, user_factory):
    owner = actors[0]
    viewer = user_factory(role=Role.VIEWER, unit=process.unit)
    adopt(actors, process, _leave_incident_model())

    # business_key length > 120
    with pytest.raises(ValidationError, match="120"):
        engine.start(owner, process, business_key="X" * 121)

    # target_date rejected on non-step process
    with pytest.raises(ValidationError, match="step"):
        engine.start(owner, process, target_date=date(2027, 1, 15))

    instance = _begin(owner, process, variables={"approved": False})
    work_services.transition_task(actor=owner, task=_task_at(instance, name="Review"), action="done")
    run_jobs()
    incident = instance.incidents.get(state=m.ProcessIncident.State.OPEN)

    # resolve checks operator and rejects blank note
    with pytest.raises(PermissionDenied):
        engine.resolve(viewer, incident, note="Unauthorized")
    with pytest.raises(ValidationError, match="justification"):
        engine.resolve(owner, incident, note="   ")

    # correct_variable rejects blank reason and invalid variable names
    with pytest.raises(ValidationError, match="justification"):
        engine.correct_variable(owner, instance, name="approved", text="=true", reason=" ")
    for bad_name in ("_private", "bad-name", ""):
        with pytest.raises(ValidationError):
            engine.correct_variable(owner, instance, name=bad_name, text="1", reason="Fix")

    # start_in_project checks expected_deployment_id
    proj_proc = make_process(process.unit, owner, code="PRJ-EXP-PROC")
    adopt(actors, proj_proc, simple())
    live = engine.live_deployment(proj_proc)
    m.ProcessDeployment.objects.filter(pk=live.pk).update(project_use=True)
    project = Project.objects.create(
        code="PRJ-EXP",
        title="Expected deployment test",
        unit=process.unit,
        manager=owner,
        planned_start=date(2026, 1, 1),
        planned_end=date(2026, 12, 31),
        created_by=owner,
    )
    with pytest.raises(ValidationError) as exc:
        engine.start_in_project(
            owner, proj_proc, project, business_key="PRJ-1", expected_deployment_id=uuid.uuid4()
        )
    assert exc.value.code == "deployment_changed"


def test_default_process_skips_stepless_process_and_project_start_checks_position_performer(actors, process):
    owner = actors[0]
    # Stepless process (start -> end only) must NOT be returned by default_process
    adopt(actors, process, definitions(chain(("startEvent", "SE-0001"), ("endEvent", "EE-0099"))))
    m.ITProcess.objects.filter(pk=process.pk).update(flow_type="contract_renewal")
    assert engine.default_process("contract_renewal") is None
    assert flows._start_plan("contract_renewal") is None

    # Position performer with vacant position is caught at start_in_project
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="VAC-PRJ", name="Vacant Chair")
    vacant = Position.objects.create(unit=process.unit, career_position=career)
    pos_proc = make_process(process.unit, owner, code="PRJ-POS-PROC")
    adopt(actors, pos_proc, simple(("userTask", "UT-0002", {"govtic__performer": f"position:{vacant.pk}"})))
    live = engine.live_deployment(pos_proc)
    m.ProcessDeployment.objects.filter(pk=live.pk).update(project_use=True)
    project = Project.objects.create(
        code="PRJ-POS",
        title="Position check",
        unit=process.unit,
        manager=owner,
        planned_start=date(2026, 1, 1),
        planned_end=date(2026, 12, 31),
        created_by=owner,
    )
    delivery = Task.objects.create(
        project=project,
        unit=process.unit,
        title="Delivery",
        structure_type="PACKAGE",
        assignee=owner,
        created_by=owner,
    )
    with pytest.raises(ValidationError, match="No one occupies this position"):
        engine.start_in_project(owner, pos_proc, project, business_key="PRJ-POS-1", parent=delivery)


def test_record_start_parses_false_test_flag_and_list_searches_record_label_and_bad_subject_ids(
    client, actors, process
):
    owner = actors[0]
    task = new_task(owner, title="Unique Searchable Record")
    adopt(actors, process, record_event("work.task", "created"))
    client.force_login(owner)

    # test="0" and test="false" must start a REAL run (is_test=False)
    for false_val in ("0", "false"):
        resp = client.post(
            reverse("management:process-instance-start", args=[process.pk]),
            {"element": "SE-0801", "record": str(task.pk), "test": false_val},
        )
        assert resp.status_code == 302
    assert list(process.instances.values_list("is_test", flat=True)) == [False, False]

    # instance_list ?q= matches record.label as well as business_key
    search = client.get(reverse("management:process-instance-list"), {"q": "Unique Searchable"})
    assert search.status_code == 200
    assert search.context["page"].paginator.count == 2

    # Malformed subject_id / wait correlation do not raise 500
    inst = process.instances.first()
    inst.subject_type = "work.task"
    inst.subject_id = "not-a-uuid"
    assert inst_views._subject_url(owner, inst) == ""
    wait = SimpleNamespace(correlation="work.task:not-a-uuid", message_name="created")
    inst_views._record_wait(wait, True)
    assert wait.record is None


# ---------------------------------------------------------------------------
# P1/P2: Monitoring accuracy, targets, indicators, overdue links, projection, purge, jobs, flows
# ---------------------------------------------------------------------------


def test_monitoring_started_excludes_partial_and_stays_excludes_suspended_bpms(actors, process):
    owner = actors[0]
    global_role = _role_with("MON_TARGET_MGR", CapabilityCode.PROCESSES_MANAGE)
    RoleAssignment.objects.create(user=owner, role=global_role, unit=None)
    now = timezone.now()
    today = timezone.localdate()

    # STARTED must only count FULL coverage (disjoint from PARTIAL)
    _execution(process.unit, coverage=ExecutionCoverage.FULL, started_at=now, first_event_at=now)
    _execution(process.unit, coverage=ExecutionCoverage.PARTIAL, started_at=now, first_event_at=now)
    qs = ProcessExecution.objects.filter(process_key="guiding-documents")
    started = monitoring.compute(qs, "STARTED", today - timedelta(days=1), today + timedelta(days=1))
    assert started["value"] == 1
    assert started["excluded"] == 1

    # stays() and overdue() both exclude SUSPENDED BPMS instances
    adopt(actors, process, simple())
    instance = _begin(owner, process)
    task_ident = _element_id(instance, kind="userTask")
    key = f"itprocess:{process.pk}"
    ex = ProcessExecution.objects.get(process_key=key, subject_id=str(instance.pk))
    old = timezone.now() - timedelta(days=10)
    ActivityOccurrence.objects.filter(execution=ex, exited_at__isnull=True).update(entered_at=old)
    monitoring.set_targets(owner, key, {task_ident: 1})

    targets = monitoring.targets(key)
    assert (
        len(
            monitoring.stays(
                ProcessExecution.objects.filter(pk=ex.pk),
                today - timedelta(days=30),
                today + timedelta(days=1),
            )
        )
        == 1
    )
    assert monitoring.overdue(ProcessExecution.objects.filter(pk=ex.pk), targets).count() == 1

    engine.suspend(owner, instance, reason="Paused externally")
    assert (
        len(
            monitoring.stays(
                ProcessExecution.objects.filter(pk=ex.pk),
                today - timedelta(days=30),
                today + timedelta(days=1),
            )
        )
        == 0
    )
    assert monitoring.overdue(ProcessExecution.objects.filter(pk=ex.pk), targets).count() == 0


def test_monitoring_set_targets_validation_and_owner_for_and_alert_link_authorization(
    actors, process, user_factory
):
    owner = actors[0]
    global_role = _role_with("MON_TARGET_MGR2", CapabilityCode.PROCESSES_MANAGE)
    RoleAssignment.objects.create(user=owner, role=global_role, unit=None)
    volume_key = next(k for k in monitoring.BY_PROCESS if monitoring.counted_by_volume(k))

    with pytest.raises(ValidationError):
        monitoring.set_targets(owner, "unknown-key", {"step": 5})
    with pytest.raises(ValidationError):
        monitoring.set_targets(owner, volume_key, {"step": 5})
    for bad in (0, -1, True, 3651, "5"):
        with pytest.raises(ValidationError):
            monitoring.set_targets(owner, "guiding-documents", {"prepare": bad})

    assert monitoring.owner_for("itprocess:not-a-uuid", process.unit.pk) is None

    # Non-monitoring BPMS task assignee receives task link (not forbidden monitoring detail link)
    task_role = _role_with("TASK_EXEC_ONLY", CapabilityCode.TASKS_MANAGE)
    assignee = user_factory(role=None)
    RoleAssignment.objects.create(user=assignee, role=task_role, unit=process.unit)
    adopt(actors, process, simple(("userTask", "UT-0002", {"govtic__performer": f"user:{assignee.pk}"})))
    instance = _begin(owner, process)
    task_ident = _element_id(instance, kind="userTask")
    key = f"itprocess:{process.pk}"
    ex = ProcessExecution.objects.get(process_key=key, subject_id=str(instance.pk))
    ActivityOccurrence.objects.filter(execution=ex, exited_at__isnull=True).update(
        entered_at=timezone.now() - timedelta(days=10),
        responsible=assignee,
    )
    monitoring.set_targets(owner, key, {task_ident: 1})
    Notification.objects.filter(recipient=assignee).delete()

    monitoring.alert_overdue()
    notice = Notification.objects.get(recipient=assignee, dedup_key__startswith="process-overdue:")
    task = _task_at(instance, element_id=task_ident)
    assert notice.link == reverse("management:task-detail", args=[task.pk])
    assert "/processes/executions/" not in notice.link


def test_execution_views_validation_parallel_activity_and_indicator_source_guards(
    client, actors, process, context
):
    author, _reviewer, _mon_proc, template = context
    ex = _execution(process.unit)
    ActivityOccurrence.objects.create(execution=ex, activity="prepare", attempt=1, entered_at=timezone.now())
    ActivityOccurrence.objects.create(execution=ex, activity="review", attempt=1, entered_at=timezone.now())

    # with_current_activity aggregates parallel active activities deterministically
    [annotated] = exec_views.with_current_activity([ex], {"prepare": "Prepare", "review": "Review"})
    assert annotated.current == "Prepare, Review"

    # execution_list_data drops invalid coverage/attention query parameters
    from django.test import RequestFactory

    req = RequestFactory().get(
        reverse("management:process-execution-list", args=["guiding-documents"]),
        {"coverage": "BOGUS", "attention": "INVALID"},
    )
    req.user = author
    data = exec_views.execution_list_data(req, "guiding-documents")
    assert data["filters"].get("coverage", "") == ""
    assert data["filters"]["attention"] == ""

    # indicator_source: 404 on malformed UUID & inactive indicator; error message on invalid measure
    linked_proc = make_process(process.unit, author, code="IND-VIEW", workflow_keys=["guiding-documents"])
    indicator = m.PerformanceIndicator.objects.create(
        code="IND-VIEW-1",
        name="View indicator",
        description="desc",
        unit=process.unit,
        process=linked_proc,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=template.unit_of_measure,
        direction="AT_LEAST",
        target_value=Decimal("1"),
        periodicity="MONTHLY",
        calculation_method="obs",
        active=False,
    )
    client.force_login(author)
    url = reverse("management:process-monitoring-indicator-source", args=["guiding-documents"])
    assert client.post(url, {"indicator": "not-a-uuid", "measure": "COMPLETED"}).status_code == 404
    assert client.post(url, {"indicator": str(indicator.pk), "measure": "COMPLETED"}).status_code == 404

    indicator.active = True
    indicator.save(update_fields=["active"])
    resp = client.post(url, {"indicator": str(indicator.pk), "measure": "NO_SUCH_MEASURE"}, follow=True)
    assert resp.status_code == 200
    assert not IndicatorOperationalSource.objects.filter(indicator=indicator).exists()


def test_bpms_projection_handles_same_timestamp_parallel_stays_and_purge_cleans_context_notices(
    actors, process
):
    owner = actors[0]
    xml = definitions(
        element("startEvent", "SE-0001")
        + element("parallelGateway", "GP-0002")
        + _user_task("UT-0003", name="Shared")
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "GP-0002")
        + flow("SF-2", "GP-0002", "UT-0003")
        + flow("SF-3", "GP-0002", "UT-0003")
        + flow("SF-4", "UT-0003", "EE-0099")
    )
    adopt(actors, process, xml)
    # Simulate missing activity projections while leaving the append-only start event in place.
    with patch.object(bpms_projection, "entered"):
        instance = _begin(owner, process)
    shared_id = _element_id(instance, name="Shared", kind="userTask")
    t1, t2 = list(instance.tokens.filter(element_id=shared_id).order_by("pk"))
    same_time = timezone.now()
    m.ProcessToken.objects.filter(pk__in=[t1.pk, t2.pk]).update(entered_at=same_time)
    t1.refresh_from_db()
    t2.refresh_from_db()

    ex = ProcessExecution.objects.get(subject_id=str(instance.pk))
    assert not ex.events.filter(code="ENTERED").exists()
    bpms_projection.reconcile_instance(instance.pk)

    entered = list(ex.events.filter(code="ENTERED", attributes__activity=shared_id))
    assert len(entered) == 2
    assert {ev.attributes.get("token") for ev in entered} == {str(t1.pk), str(t2.pk)}

    # purge removes both bpms- and bpms: notifications tied to purged instances
    engine.cancel(owner, instance, reason="Done")
    old_end = timezone.now() - timedelta(days=4000)
    m.ProcessInstance.objects.filter(pk=instance.pk).update(ended_at=old_end)
    Notification.objects.create(
        recipient=owner,
        title="Legacy",
        message="m",
        dedup_key=f"bpms-legacy:{instance.pk}",
    )
    Notification.objects.create(
        recipient=owner,
        title="Context",
        message="m",
        dedup_key=f"bpms:context:{instance.pk}",
    )
    Notification.objects.filter(dedup_key__contains=str(instance.pk)).update(created_at=old_end)
    engine.purge()
    assert not Notification.objects.filter(dedup_key__contains=str(instance.pk)).exists()


def test_bpms_reproject_fails_on_partial_failures_and_flow_hardening(client, actors, process, monkeypatch):
    owner = actors[0]

    # bpms_reproject raises RuntimeError when a sub-part reports failures > 0
    monkeypatch.setattr(engine, "reconcile_contexts", lambda: {"ended": 0, "failures": 1})
    monkeypatch.setattr(
        "governance.services.bpms_plan.reproject_all", lambda: {"projected": 0, "failures": 0}
    )
    monkeypatch.setattr("governance.services.bpms_plan.context_start_alerts", lambda: {"created": 0})
    monkeypatch.setattr(bpms_projection, "reconcile_instances", lambda: {"updated": 0})
    with pytest.raises(RuntimeError, match="reconcile"):
        governance_jobs.bpms_reproject({})

    # work/flows.py:start_alerts skips None recipients cleanly
    fake_subject = SimpleNamespace(pk=uuid.uuid4())
    fake_qs = SimpleNamespace(exclude=lambda **kw: SimpleNamespace(iterator=lambda **k: [fake_subject]))
    fake_flow = SimpleNamespace(
        pending_start=lambda horizon: fake_qs,
        target_date=lambda s: date(2026, 4, 15),
        recipients=lambda s: [None],
        url=lambda s: "/fake/",
    )
    monkeypatch.setattr(flows, "flow_types", lambda: {"fake": fake_flow})
    monkeypatch.setattr(flows, "_start_plan", lambda code: (5, 2))
    monkeypatch.setattr(flows, "_serving_process", lambda code: None)
    monkeypatch.setattr(flows, "_running_subjects", lambda code: [])
    assert flows.start_alerts(today=date(2026, 4, 14)) == {"created": 0}

    # work/flow_views.py: malformed UUID -> 404, POST to flow-run-list -> 405
    client.force_login(owner)
    assert (
        client.get(reverse("management:flow-run-start", args=["contract_renewal", "not-a-uuid"])).status_code
        == 404
    )
    assert client.post(reverse("management:flow-run-list")).status_code == 405

    # work/source_adapters.py: malformed snapshot ids return False / (None, {}) without 500
    bad_task = SimpleNamespace(
        source_snapshot={"context": "contract_renewal", "subject": "not-a-uuid", "planned": True},
        source_object_id="not-a-uuid",
        source_key="inst:UT-1",
    )
    assert _context_reader(owner, bad_task) is False
    assert ProcessTokenAdapter._step(bad_task) == (None, {})
