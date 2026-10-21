"""MCP regressions for mitigation reads and link evidence in the review workflow."""

import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from compliance.models import AssessmentState, CampaignStatus, EvidenceArtifact
from compliance.services.workflow import start_campaign
from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent, Role
from governance.services import institutional_risks
from tests.support.access_tokens import mcp_key, rpc
from tests.support.compliance import catalog_factory as catalog_factory
from tests.support.institutional_grc import grc_case as _fixture_grc_case
from tests.support.work import grant_work_management
from work.models import Task

pytestmark = pytest.mark.django_db
grc_case = _fixture_grc_case

BASE = "management/compliance/"


def tool_request(client, raw, method, path, data=None):
    arguments = {"path": path}
    if method != "GET":
        arguments.update(method=method, data=data or {})
    response = rpc(
        client, raw, "tools/call", {"name": "get" if method == "GET" else "write", "arguments": arguments}
    )
    assert response.status_code == 200
    result = response.json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    status = int(status.removeprefix("HTTP "))
    assert result["isError"] == (status >= 400)
    return status, json.loads(body)


@pytest.fixture
def mitigation_case(grc_case, user_factory, unit):
    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    assignee = user_factory(role=None)
    grant_work_management(assignee, unit=unit)
    risk.external_decision_required = True
    risk.save()
    task = institutional_risks.add_treatment_task(
        risk,
        owner,
        title="Document access separation",
        description="Prepare the access matrix",
        assignee=assignee,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    return owner, assignee, risk, task


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("actor_name", ["owner", "assignee"])
@pytest.mark.parametrize("transport", ["api", "mcp"])
def test_mitigation_get_in_autocommit_is_read_only(mitigation_case, client, actor_name, transport):
    owner, assignee, _, task = mitigation_case
    actor = {"owner": owner, "assignee": assignee}[actor_name]
    if transport == "mcp":
        _, raw = mcp_key(actor)
        assert rpc(client, raw, "ping").status_code == 200
    else:
        client.force_login(actor)
    before = Task.objects.values().get(pk=task.pk)
    activities = task.activities.count()
    assert connection.get_autocommit() and not connection.in_atomic_block
    with CaptureQueriesContext(connection) as queries:
        if transport == "mcp":
            status, body = tool_request(client, raw, "GET", f"tasks/{task.pk}")
        else:
            response = client.get(f"/api/v1/tasks/{task.pk}/")
            status, body = response.status_code, response.json()
    assert status == 200, body
    assert body["id"] == str(task.pk)
    transitions = {item["target_status"]: item for item in body["transitions"]}
    for target in ("IN_PROGRESS", "DONE"):
        assert not transitions[target]["allowed"]
        assert "external decision" in transitions[target]["reason"]
    # Credential telemetry checks its own row even for an empty update; it is independent of task reads.
    locking_queries = [
        query["sql"]
        for query in queries
        if ("FOR UPDATE" in query["sql"].upper() and '"core_accesstoken"' not in query["sql"])
        or "pg_advisory_xact_lock" in query["sql"]
    ]
    assert not locking_queries, locking_queries
    assert Task.objects.values().get(pk=task.pk) == before
    assert task.activities.count() == activities


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_mcp_mitigation_execution_rechecks_decision_and_keeps_locks(
    mitigation_case, client, user_factory, tmp_path, settings
):
    from tests.support.institutional_grc import pdf_upload

    settings.MEDIA_ROOT = tmp_path
    owner, assignee, risk, task = mitigation_case
    _, raw = mcp_key(assignee, allow_write=True)
    path = f"tasks/{task.pk}"
    risk.external_decision_required = False
    risk.save()
    status, body = tool_request(client, raw, "GET", path)
    assert status == 200
    assert next(item for item in body["transitions"] if item["target_status"] == "IN_PROGRESS")["allowed"]
    # A display option is not authorization: the mutation must read the new requirement.
    risk.external_decision_required = True
    risk.save()
    for action in ("start", "done"):
        status, body = tool_request(client, raw, "POST", path + "/" + action, {"justification": "Done"})
        assert status == 400 and "external decision" in json.dumps(body)
        task.refresh_from_db()
        assert task.status == "TODO"
    referral = institutional_risks.send_treatment(
        risk, owner, authority="Test committee", reference="TEST-DECISION", expected_on=timezone.localdate()
    )
    institutional_risks.return_treatment(
        referral,
        user_factory(role=Role.GOVERNANCE_MANAGER),
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Synthetic test decision",
        document=pdf_upload(),
    )
    for action, expected in (("start", "IN_PROGRESS"), ("done", "DONE")):
        with CaptureQueriesContext(connection) as queries:
            status, body = tool_request(
                client, raw, "POST", path + "/" + action, {"justification": "Done and verified"}
            )
        assert status == 200, body
        assert body["status"] == expected
        assert any(
            "governance_governancerisk" in query["sql"] and "FOR UPDATE" in query["sql"] for query in queries
        )
        assert any("pg_advisory_xact_lock" in query["sql"] for query in queries)
        task.refresh_from_db()
        assert task.status == expected


def test_mcp_task_execution_still_requires_authorized_planning(client, user_factory):
    from tests.support.planning_helpers import plan_execution
    from work.services import create_task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(owner)
    task = create_task(actor=owner, title="Planned activity", assignee=owner)
    plan_execution(task=task)
    revision = task.planning_action_links.get().action.plan_revision
    type(revision).objects.filter(pk=revision.pk).update(state="DRAFT")
    _, raw = mcp_key(owner, allow_write=True)
    path = f"tasks/{task.pk}"
    for action in ("start", "done"):
        status, body = tool_request(client, raw, "POST", path + "/" + action)
        assert status == 400 and "current plan or urgent authorization" in json.dumps(body)
        task.refresh_from_db()
        assert task.status == "TODO"
    type(revision).objects.filter(pk=revision.pk).update(state="APPROVED")
    for action, expected in (("start", "IN_PROGRESS"), ("done", "DONE")):
        status, body = tool_request(client, raw, "POST", path + "/" + action)
        assert status == 200 and body["status"] == expected


@pytest.fixture
def campaign_case(grc_case):
    owner, reviewer, baseline, _, risk = grc_case
    campaign = start_campaign(
        program=baseline.program,
        name="MCP evidence review",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=owner,
        reviewer=reviewer,
    )
    return owner, reviewer, campaign, campaign.assessments.get(), risk


def test_mcp_link_evidence_survives_return_and_partial_approval(campaign_case, client):
    owner, reviewer, campaign, assessment, risk = campaign_case
    key, raw = mcp_key(owner, allow_write=True)
    _, review_raw = mcp_key(reviewer, allow_write=True)
    path = BASE + f"assessments/{assessment.pk}"
    execution = assessment.test_runs.get()
    assert (
        tool_request(client, raw, "PATCH", BASE + f"test-executions/{execution.pk}", {"result": "FAIL"})[0]
        == 200
    )
    assert (
        tool_request(
            client,
            raw,
            "PATCH",
            path,
            {"result": "PARTIAL", "actual_maturity": 2, "justification": "Pilot sample has gaps"},
        )[0]
        == 200
    )
    assert tool_request(client, raw, "POST", path + "/submit")[0] == 400
    assert tool_request(client, raw, "PATCH", path, {"risks": [str(risk.pk)]})[0] == 200
    assert tool_request(client, raw, "POST", path + "/submit")[0] == 400
    payload = {
        "assessment": str(assessment.pk),
        "test_execution": str(execution.pk),
        "title": "Access matrix sample",
        "description": "Pilot sample only; incomplete segregation criteria",
        "url": "https://evidence.example/access-matrix",
        "erl_code": "ERL-01",
        "valid_until": str(timezone.localdate() + timedelta(days=30)),
        "shared_with_descendants": True,
    }
    status, body = tool_request(client, raw, "POST", BASE + "evidence", payload)
    assert status == 201, body
    evidence = EvidenceArtifact.objects.get(pk=body["id"])
    assert assessment.evidence.count() == 1
    for field in ("title", "description", "url", "erl_code", "shared_with_descendants"):
        assert getattr(evidence, field) == payload[field]
    assert evidence.valid_until.isoformat() == payload["valid_until"]
    assert evidence.test_execution_id == execution.pk
    assert evidence.uploaded_by == owner and evidence.kind == "LINK"
    event = AuditEvent.objects.get(object_id=str(evidence.pk), action="CREATE")
    assert (event.actor, event.source, event.metadata["access_key"]) == (owner, "MCP", key.key_id)
    assert tool_request(client, raw, "POST", path + "/submit")[0] == 200
    assert tool_request(client, raw, "POST", path + "/approve")[0] == 403
    assert (
        tool_request(client, review_raw, "POST", path + "/return", {"notes": "Describe limitations"})[0]
        == 200
    )
    assert (
        tool_request(client, raw, "PATCH", path, {"justification": "Sample limitations documented"})[0] == 200
    )
    assert tool_request(client, raw, "POST", path + "/submit")[0] == 200
    assert (
        tool_request(client, review_raw, "POST", path + "/approve", {"notes": "Partial result verified"})[0]
        == 200
    )
    assessment.refresh_from_db()
    campaign.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED and assessment.result == "PARTIAL"
    assert assessment.actual_maturity == 2 and assessment.evidence.get() == evidence
    assert campaign.status == CampaignStatus.COMPLETED
    assert assessment.findings.get().risks.filter(pk=risk.pk).exists()
    assert tool_request(client, raw, "POST", BASE + "evidence", payload)[0] == 400
    assert tool_request(client, raw, "PATCH", path, {"justification": "Late update"})[0] == 400
    assert assessment.evidence.count() == 1

    # Corrective-action links use the same JSON endpoint, under their own owner permissions.
    status, action = tool_request(
        client,
        review_raw,
        "POST",
        BASE + "actions",
        {
            "finding": str(assessment.findings.get().pk),
            "title": "Formalize access criteria",
            "description": "Address the documented gap",
            "owner": owner.pk,
            "due_date": str(timezone.localdate() + timedelta(days=30)),
        },
    )
    assert status == 201, action
    action_payload = {
        "finding_action": action["id"],
        "title": "Correction evidence",
        "description": "Revised criteria",
        "url": "https://evidence.example/correction",
    }
    status, body = tool_request(client, raw, "POST", BASE + "evidence", action_payload)
    assert status == 201, body
    action_evidence = EvidenceArtifact.objects.get(pk=body["id"])
    assert str(action_evidence.finding_action_id) == action["id"] and action_evidence.assessment_id is None
    event = AuditEvent.objects.get(object_id=str(action_evidence.pk), action="CREATE")
    assert (event.actor, event.source, event.metadata["access_key"]) == (owner, "MCP", key.key_id)
    assert (
        tool_request(
            client, raw, "POST", BASE + "evidence", {**action_payload, "assessment": str(assessment.pk)}
        )[0]
        == 400
    )
    assert EvidenceArtifact.objects.filter(finding_action_id=action["id"]).count() == 1
    assert verify_chain()["status"] == "ok"


@pytest.mark.parametrize("refusal", ["read_only", "wrong_executor", "wrong_scope", "cancelled", "approved"])
def test_mcp_link_evidence_preserves_write_guards(campaign_case, client, user_factory, other_unit, refusal):
    from compliance.services.workflow import approve_assessment, cancel_campaign, submit_assessment
    from core.models import RoleAssignment

    owner, reviewer, campaign, assessment, risk = campaign_case
    actor = owner
    if refusal == "wrong_executor":
        actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    elif refusal == "wrong_scope":
        RoleAssignment.objects.filter(user=owner, role_id=Role.GOVERNANCE_MANAGER).update(unit=other_unit)
    elif refusal == "cancelled":
        cancel_campaign(campaign, owner, reason="Campaign cancelled")
    elif refusal == "approved":
        assessment.result, assessment.actual_maturity, assessment.justification = (
            "NONCONFORMING",
            0,
            "Documented failure",
        )
        assessment.save()
        assessment.test_runs.update(result="FAIL")
        assessment.risks.add(risk)
        submit_assessment(assessment, owner)
        approve_assessment(assessment, reviewer)
    _, raw = mcp_key(actor, allow_write=refusal != "read_only")
    payload = {
        "assessment": str(assessment.pk),
        "title": "Refused evidence",
        "url": "https://evidence.example/refused",
    }
    if refusal == "read_only":
        response = rpc(
            client,
            raw,
            "tools/call",
            {"name": "write", "arguments": {"method": "POST", "path": BASE + "evidence", "data": payload}},
        )
        assert response.json()["error"]["code"] == -32602
    else:
        status, body = tool_request(client, raw, "POST", BASE + "evidence", payload)
        assert status == (403 if refusal == "wrong_executor" else 400), body
    assert not assessment.evidence.exists()


@pytest.mark.parametrize(
    "invalid", [{"file": "base64-is-not-an-upload"}, {"url": "not a URL"}, {"url": ""}, {"assessment": None}]
)
def test_mcp_link_evidence_validates_json_fields(campaign_case, client, invalid):
    owner, _, _, assessment, _ = campaign_case
    _, raw = mcp_key(owner, allow_write=True)
    payload = {
        "assessment": str(assessment.pk),
        "title": "Invalid evidence",
        "url": "https://evidence.example/invalid",
        **invalid,
    }
    status, body = tool_request(client, raw, "POST", BASE + "evidence", payload)
    assert status == 400, body
    if "file" in invalid:
        assert "file" in body["error"]["detail"]
    assert not assessment.evidence.exists()


@pytest.mark.parametrize("encoding", ["json", "form", "multipart"])
def test_evidence_api_accepts_links_and_keeps_multipart_uploads(
    campaign_case, client, tmp_path, settings, encoding
):
    from urllib.parse import urlencode

    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.MEDIA_ROOT = tmp_path
    owner, _, _, assessment, _ = campaign_case
    client.force_login(owner)
    payload = {"assessment": str(assessment.pk), "title": "Evidence via " + encoding}
    if encoding == "multipart":
        payload["file"] = SimpleUploadedFile(
            "evidence.txt", b"Access matrix sample", content_type="text/plain"
        )
        response = client.post("/api/v1/" + BASE + "evidence/", payload)
    else:
        payload["url"] = "https://evidence.example/" + encoding
        response = client.post(
            "/api/v1/" + BASE + "evidence/",
            payload if encoding == "json" else urlencode(payload),
            content_type="application/json" if encoding == "json" else "application/x-www-form-urlencoded",
        )
    assert response.status_code == 201, response.content
    evidence = assessment.evidence.get()
    assert evidence.kind == ("FILE" if encoding == "multipart" else "LINK")
    if encoding == "multipart":
        with evidence.file.open("rb") as stored:
            assert stored.read() == b"Access matrix sample"


def test_evidence_openapi_and_mcp_describe_json_link_creation(client, user_factory):
    _, raw = mcp_key(user_factory(role=Role.GOVERNANCE_MANAGER), allow_write=True)
    path = "/api/v1/" + BASE + "evidence/"
    response = rpc(
        client,
        raw,
        "tools/call",
        {"name": "describe_collection", "arguments": {"collection": BASE + "evidence", "path": path}},
    )
    schema = json.loads(response.json()["result"]["content"][0]["text"])
    content = schema["paths"][path]["post"]["requestBody"]["content"]
    assert set(content) == {"application/json", "application/x-www-form-urlencoded", "multipart/form-data"}
