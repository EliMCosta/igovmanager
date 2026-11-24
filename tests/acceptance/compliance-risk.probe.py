"""Explicit fixture preparation and persisted verification for the isolated runner."""

import hashlib
import json
import os
import time
from datetime import timedelta
from pathlib import Path

from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ExternalAuditDiligence,
    ExternalAuditEngagement,
    FindingAction,
    FindingConfirmation,
)
from core.models import BackgroundJob, User, UserIdentity
from governance.models import GovernanceRisk, GRCReport, PlanningAction
from governance.services import pdca

folder = Path(os.environ["GRC_JOURNEY_OUTPUT"])
program = ComplianceProgram.objects.get(code="ACE-TIC")
control = program.current_baseline.controls.get(control__code="TDA-06")
action = PlanningAction.objects.get(code="ACE-ACAO-01", plan_revision__state="APPROVED")
today = timezone.localdate()
if os.environ["GRC_JOURNEY_STAGE"] == "prepare":
    # These are clone-only fixture adjustments, recorded separately from browser steps.
    UserIdentity.objects.update(preferred_language="en")
    operator = User.objects.get(username="operator.local")
    operator.set_password("GovTicDemo!2026")
    operator.save(update_fields=["password"])
    from integrations.models import GLPIConnection

    GLPIConnection.objects.update(enabled=False)
    assert not program.baselines.filter(state="DRAFT").exists(), (
        "Discard the acceptance program's draft in a dedicated fixture before running"
    )
    from governance.services.planning_workspace import recorders

    candidates = recorders(
        User.objects.get(username="bruno.governanca"),
        action.plan_revision.plan.cycle,
        action.plan_revision.plan.approval_body,
    )
    reviewer = next(user for user in candidates if user.username == "diego.arquiteto")
    setup = {
        "baseURL": os.environ["ACCEPTANCE_BASE_URL"],
        "run": os.environ["GRC_JOURNEY_ID"],
        "today": str(today),
        "due": str(today + timedelta(days=20)),
        "tic": str(program.unit_id),
        "program": str(program.pk),
        "control": str(control.pk),
        "release": str(program.current_baseline.release_id),
        "parentBaseline": str(program.parent.current_baseline_id),
        "catalogControl": str(control.control_id),
        "diego": str(User.objects.get(username="diego.arquiteto").pk),
        "carla": str(User.objects.get(username="carla.conformidade").pk),
        "bruno": str(User.objects.get(username="bruno.governanca").pk),
        "approver": str(reviewer.pk),
        "planningReviewer": reviewer.username,
        "sourceAction": str(action.pk),
        "sourceRevision": str(action.plan_revision_id),
        "planCreate": reverse(
            "management:planning-plan-revision-create", args=[action.plan_revision.plan_id]
        ),
        "cycle": str(action.plan_revision.plan.cycle_id),
        "reports": reverse("compliance:report-list"),
        "auditCreate": reverse("compliance:external-audit-engagement-create", args=[program.pk]),
    }
    setup["actor_roles"] = {
        user.username: list(user.role_assignments.values("role__code", "role__name", "unit__code"))
        for user in User.objects.filter(
            username__in=[
                "bruno.governanca",
                "diego.arquiteto",
                "carla.conformidade",
                "hugo.auditor",
                "iris.leitora",
                "katia.tic",
                "fabio.fiscal",
                "admin.local",
                "operator.local",
                "lucia.inconsistente",
            ]
        )
    }
    (folder / "setup.json").write_text(json.dumps(setup, indent=2))
    old = action.plan_revision
    (folder / "source-history.json").write_text(
        json.dumps(
            {
                "revision": str(old.pk),
                "content_hash": old.content_hash,
                "snapshot_sha256": old.snapshot_sha256,
                "snapshot_digest": hashlib.sha256(
                    json.dumps(old.snapshot, sort_keys=True).encode()
                ).hexdigest(),
                "baseline": str(program.current_baseline_id),
            }
        )
    )
    from tests.support.planning import _blank_pdf

    (folder / "downloads").mkdir(exist_ok=True)
    (folder / "downloads" / "decision.pdf").write_bytes(_blank_pdf().read())
    print(
        json.dumps(
            {
                "fixture": "clone",
                "changes": [
                    "preferred language=en",
                    "operator.local demo password enabled",
                    "GLPI connections disabled in clone; integrations remain simulated",
                ],
                "baseline": str(program.current_baseline_id),
                "authorized_source": bool(pdca.action_authorized(action)),
            }
        )
    )
else:
    state = json.loads((folder / "state.json").read_text())
    from governance.models import ICTPlanRevision

    source = json.loads((folder / "source-history.json").read_text())
    old = ICTPlanRevision.objects.get(pk=source["revision"])
    assert old.content_hash == source["content_hash"] and old.snapshot_sha256 == source["snapshot_sha256"]
    assert (
        hashlib.sha256(json.dumps(old.snapshot, sort_keys=True).encode()).hexdigest()
        == source["snapshot_digest"]
    )
    assert program.baselines.filter(pk=source["baseline"]).exists()
    assert GovernanceRisk.objects.filter(code=("GRC-" + os.environ["GRC_JOURNEY_ID"]).upper()).count() == 1
    jobs = BackgroundJob.objects.filter(created_at__gte=state["startedAt"])
    for _ in range(120):
        if not jobs.exclude(status="SUCCEEDED").exists():
            break
        time.sleep(0.5)
    assert jobs.exists() and not jobs.exclude(status="SUCCEEDED").exists(), list(
        jobs.values("job_type", "status", "last_error")
    )
    risk = GovernanceRisk.objects.get(pk=state["risk"])
    result = {
        "risk": {
            "id": str(risk.pk),
            "status": risk.status,
            "residual": risk.residual_score,
            "history": list(
                risk.assessments.values("status", "rationale", "residual_probability", "residual_impact")
            ),
            "mitigations": list(risk.treatment_actions.values("task__status", "finding_action__status")),
        },
        "planning_authorized": bool(pdca.require_risk(risk)),
        "source_history_preserved": source,
        "new_revision": list(
            action.plan_revision.plan.revisions.filter(pk=state["revision"]).values("state", "revision")
        ),
        "baseline": list(program.baselines.filter(pk=state["baseline"]).values("state", "revision")),
        "assessments": list(
            ControlAssessment.objects.filter(pk__in=state["assessments"]).values(
                "state", "result", "submitted_by__username", "approved_by__username", "snapshot"
            )
        ),
        "findings": list(ComplianceFinding.objects.filter(risks=risk).values("title", "assessment_id")),
        "confirmations": list(
            FindingConfirmation.objects.filter(finding__risks=risk).values("result", "reviewer__username")
        ),
        "reports": list(
            ComplianceReport.objects.filter(pk__in=state["reports"]).values("status", "format", "error")
        ),
        "grc_reports": list(
            GRCReport.objects.filter(pk__in=state["grcReports"]).values(
                "state", "generation_state", "version", "snapshot", "file_hashes"
            )
        ),
        "jobs": list(
            BackgroundJob.objects.filter(created_at__gte=state["startedAt"]).values(
                "job_type", "status", "last_error"
            )
        ),
    }
    assert risk.status == "CLOSED" and risk.residual_score == 6
    # The risk shares the two finding actions as well as its standalone mitigation task.
    assert sorted(
        (row["task__status"] or row["finding_action__status"]) for row in result["risk"]["mitigations"]
    ) == ["COMPLETED", "COMPLETED", "DONE"]
    assert result["new_revision"][0]["state"] == "APPROVED"
    assert result["baseline"][0]["state"] == "ACTIVE"
    # The partial result stays; the correction is confirmed once without a new assessment.
    assert [row["result"] for row in result["assessments"]] == ["PARTIAL"]
    assert [row["result"] for row in result["confirmations"]] == ["PASS"]
    assert all(row["state"] == AssessmentState.APPROVED for row in result["assessments"])
    assert all(row["status"] == "READY" for row in result["reports"])
    assert all(row["generation_state"] == "READY" for row in result["grc_reports"])
    (folder / "persisted.json").write_text(
        json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2)
    )
    verified_downloads = []
    for index, report_id in enumerate(state["grcReports"], start=1):
        report = GRCReport.objects.get(pk=report_id)
        for extension in ("CSV", "PDF"):
            downloaded = folder / "downloads" / f"risks-v{index}.{extension.lower()}"
            digest = hashlib.sha256(downloaded.read_bytes()).hexdigest()
            assert digest == report.file_hashes[extension]
            verified_downloads.append({"file": downloaded.name, "sha256": digest, "report": report_id})
    for report in ComplianceReport.objects.filter(pk__in=state["reports"]):
        downloaded = folder / "downloads" / f"ssdp-{report.pk}.{report.format.lower()}"
        digest = hashlib.sha256(downloaded.read_bytes()).hexdigest()
        assert digest == report.sha256
        verified_downloads.append({"file": downloaded.name, "sha256": digest, "report": str(report.pk)})
    engagement = ExternalAuditEngagement.objects.get(
        pk=state["auditURL"].split("?")[0].rstrip("/").split("/")[-1]
    )
    assert engagement.status == "CLOSED"
    diligences = list(
        ExternalAuditDiligence.objects.filter(engagement=engagement).values(
            "status", "closed_at", "owner__username", "closed_by__username"
        )
    )
    assert diligences and all(row["status"] == "CLOSED" for row in diligences)
    corrections = list(
        FindingAction.objects.filter(finding__risks=risk).values(
            "status", "completed_at", "finding__external_report_id", "completed_by__username"
        )
    )
    assert len(corrections) == 2 and all(row["status"] == "COMPLETED" for row in corrections)
    assert (
        next(row["completed_at"] for row in corrections if row["finding__external_report_id"])
        >= engagement.updated_at
    )
    result["external_audit"] = {
        "status": engagement.status,
        "administrative_closed_at": engagement.updated_at,
        "diligences": diligences,
        "corrective_actions": corrections,
    }
    result["verified_downloads"] = verified_downloads
    assert jobs.filter(job_type="notification.email").exists()
    from core.management.commands.verify_audit import verify_chain

    result["audit"] = verify_chain()
    (folder / "persisted.json").write_text(
        json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2)
    )
    print(json.dumps(result, cls=DjangoJSONEncoder))
