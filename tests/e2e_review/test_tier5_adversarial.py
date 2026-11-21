"""Tier 5 — Adversarial Coverage Hardening (M5 Phase 2).

Targets high-risk cross-subsystem attack surfaces, boundary overflows, rollback
atomicity, XSS/i18n template rendering, blocked-storage frontend behavior,
unsaved/role-holder SoD invariants, admin read-only error remapping, and
whole-repo contract integrity across Milestones M1–M5.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from babel.messages.pofile import read_po
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Q
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework.test import APIClient

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    FindingSeverity,
)
from compliance.permissions import same_or_overlapping_party
from compliance.services.dashboard import decision_sources
from compliance.services.diligences import create_external_audit_engagement
from compliance.services.findings import create_external_audit_report, sync_owner_task
from compliance.services.programs import archive_program
from core.access_control import ensure_access_catalog
from core.holders import assign, holder_for
from core.management.commands.verify_audit import verify_chain
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Holder,
    JobPosition,
    JobPositionKind,
    JobStatus,
    Position,
    Role,
    RoleAssignment,
)
from core.positions import save_position
from governance.bpm_models import ProcessCycle, ProcessModelRevision
from governance.bpms_models import ProcessDeployment
from governance.management_views.process_execution import _period
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    ITProcess,
    Supplier,
)
from governance.services.bpms_engine import can_change_owner
from governance.services.grc_work import PENDING, close_stale
from governance.services.guiding_documents import record_transition
from integrations.glpi import GLPIError
from integrations.jobs import _normalize_external_id
from integrations.operations import _followup_id, _parse_delay_minutes, _parse_priority
from tests.e2e_review.conftest import mcp_rpc_call
from tests.support.it_processes import make_process
from tests.support.process_reference import REVIEWED, source_digest
from work.decision_links import attach_decision_tasks
from work.models import Task, TaskPoolPolicy, TaskStatus


def _minimal_pdf_bytes() -> bytes:
    from io import BytesIO

    from pypdf import PdfWriter

    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(buf)
    return buf.getvalue()


def test_t5_01_theme_js_blocked_localstorage_preserves_profile_and_session_choices(repo_root: Path):
    """Blocked localStorage must keep server-rendered choices and allow in-memory session updates."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js runtime not installed in test environment.")
    script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const root = { dataset: { themeChoice: "dark", density: "compact" } };
let mediaCb = null;
let events = 0;
const media = { matches: false, addEventListener: (_, cb) => { mediaCb = cb; } };
const ctx = {
  document: { documentElement: root, dispatchEvent() { events += 1; } },
  Event: class Event { constructor(t) { this.type = t; } },
  window: {
    matchMedia: () => media,
    get localStorage() { throw new Error("SecurityError: storage disabled"); },
  },
};
ctx.window.document = ctx.document;
vm.runInNewContext(code, ctx);
const states = [];
states.push({ step: "init", ...root.dataset });
ctx.window.govticTheme.setTheme("light");
ctx.window.govticTheme.setDensity("comfortable");
states.push({ step: "explicit_light", ...root.dataset, events });
media.matches = true;
mediaCb();
states.push({ step: "os_dark_ignored_under_light", ...root.dataset, events });
ctx.window.govticTheme.setTheme("system");
states.push({ step: "system_follows_os_dark", ...root.dataset, events });
console.log(JSON.stringify(states));
"""
    proc = subprocess.run(
        [node, "-e", script, str(repo_root / "static/js/theme.js")],
        capture_output=True,
        text=True,
        check=True,
    )
    states = json.loads(proc.stdout)
    assert states[0] == {"step": "init", "themeChoice": "dark", "density": "compact", "theme": "dark"}
    assert states[1]["themeChoice"] == "light"
    assert states[1]["density"] == "comfortable"
    assert states[1]["theme"] == "light"
    assert states[1]["events"] == 2
    assert states[2]["theme"] == "light"
    assert states[2]["events"] == 2
    assert states[3]["themeChoice"] == "system"
    assert states[3]["theme"] == "dark"
    assert states[3]["events"] == 3

    # Read-only / quota-exceeded storage: getItem() returns stale values while setItem/removeItem throw.
    quota_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const root = { dataset: {} };
const media = { matches: false, addEventListener: () => {} };
const backing = { "govtic-theme": "light", "govtic-density": "compact" };
const ctx = {
  document: { documentElement: root, dispatchEvent() {} },
  Event: class Event { constructor(t) { this.type = t; } },
  window: {
    matchMedia: () => media,
    localStorage: {
      getItem: (k) => (k in backing ? backing[k] : null),
      setItem: () => { throw new Error("QuotaExceededError"); },
      removeItem: () => { throw new Error("QuotaExceededError"); },
    },
  },
};
ctx.window.document = ctx.document;
vm.runInNewContext(code, ctx);
const out = [];
out.push({ step: "initial", ...root.dataset });
ctx.window.govticTheme.setTheme("dark");
out.push({ step: "after_dark", ...root.dataset });
ctx.window.govticTheme.setTheme("system");
out.push({ step: "after_system", ...root.dataset });
console.log(JSON.stringify(out));
"""
    quota_proc = subprocess.run(
        [node, "-e", quota_script, str(repo_root / "static/js/theme.js")],
        capture_output=True,
        text=True,
        check=True,
    )
    quota_states = json.loads(quota_proc.stdout)
    assert quota_states[0] == {
        "step": "initial",
        "theme": "light",
        "themeChoice": "light",
        "density": "compact",
    }
    assert quota_states[1] == {
        "step": "after_dark",
        "theme": "dark",
        "themeChoice": "dark",
        "density": "compact",
    }
    assert quota_states[2] == {
        "step": "after_system",
        "theme": "light",
        "themeChoice": "system",
        "density": "compact",
    }


@pytest.mark.django_db
def test_t5_02_compliance_sod_unsaved_holders_and_role_subset_deadlock(unit, user_factory):
    """Distinct unsaved Holder(id=None) instances must not falsely collide; same seat/role or subset deadlocks must."""
    ensure_access_catalog()
    u_exec = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="t5_sod_exec")
    u_rev = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="t5_sod_rev")

    # Distinct unsaved holders with explicit id=None must NOT match via None == None.
    unsaved_exec = Holder(id=None, role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    unsaved_rev = Holder(id=None, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    assert same_or_overlapping_party(None, unsaved_exec, None, unsaved_rev) is False

    # Two distinct unsaved Holder objects pointing to the same vacant position MUST collide.
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="T5-VAC", name="T5 Vacant")
    vacant = save_position(Position(unit=unit, career_position=career, occupant=None))
    assert (
        same_or_overlapping_party(
            None,
            Holder(position=vacant),
            None,
            Holder(position=vacant),
        )
        is True
    )

    # Two distinct unsaved Holder objects pointing to the same (role, unit) MUST collide.
    assert (
        same_or_overlapping_party(
            None,
            Holder(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit),
            None,
            Holder(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit),
        )
        is True
    )

    # Deadlocked distinct roles: every member of reviewer role also holds executor role (R <= E).
    RoleAssignment.objects.create(user=u_rev, role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    h_exec = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    h_rev = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    assert same_or_overlapping_party(None, h_exec, None, h_rev) is True
    # Person vs role: u_rev is the reviewer role's only member, so no one else could review.
    assert same_or_overlapping_party(u_rev, None, None, h_rev) is True

    # Adding an independent reviewer member breaks the subset deadlock.
    user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="t5_sod_rev_indep")
    assert same_or_overlapping_party(None, h_exec, None, h_rev) is False
    # ...and lets another member review u_rev's work (review actions refuse the executor).
    assert same_or_overlapping_party(u_rev, None, None, h_rev) is False
    assert same_or_overlapping_party(u_exec, None, None, h_rev) is False


def test_t5_03_workflow_next_action_xss_escaping_i18n_and_can_act_matrix():
    """_workflow_next_action.html escapes XSS payloads and renders Waiting/Next-in-charge cleanly across locales."""
    xss = "<script>alert('t5')</script>"
    html_wait = render_to_string(
        "management/_workflow_next_action.html",
        {
            "next_action": {
                "can_act": False,
                "responsible": xss,
                "action": "Review assessments",
                "action_label": "View campaign assessments",
                "action_url": "#campaign-assessments",
            }
        },
    )
    assert "<script>" not in html_wait
    assert "&lt;script&gt;alert(&#x27;t5&#x27;)&lt;/script&gt;" in html_wait
    assert 'href="#campaign-assessments"' in html_wait
    assert "Waiting for " in html_wait
    assert "Next in charge:" not in html_wait

    # Deduplication when action == action_label.
    html_dedup = render_to_string(
        "management/_workflow_next_action.html",
        {
            "next_action": {
                "can_act": False,
                "responsible": "Alice",
                "action": "View campaign assessments",
                "action_label": "View campaign assessments",
                "action_url": "#campaign-assessments",
            }
        },
    )
    assert html_dedup.count("View campaign assessments") == 1
    assert "Waiting for Alice" in html_dedup

    # Localized pt-BR and es rendering.
    with translation.override("pt-br"):
        html_pt = render_to_string(
            "management/_workflow_next_action.html",
            {
                "next_action": {
                    "can_act": False,
                    "responsible": "Maria",
                    "action": "Avaliações",
                    "action_label": "Abrir",
                    "action_url": "#open",
                }
            },
        )
    assert "Aguardando Maria" in html_pt

    with translation.override("es"):
        html_es = render_to_string(
            "management/_workflow_next_action.html",
            {
                "next_action": {
                    "can_act": False,
                    "responsible": "Carlos",
                    "action": "Evaluaciones",
                    "action_label": "Abrir",
                    "action_url": "#open",
                }
            },
        )
    assert "Esperando a Carlos" in html_es

    # can_act=True preserves Next in charge heading.
    html_act = render_to_string(
        "management/_workflow_next_action.html",
        {
            "next_action": {
                "can_act": True,
                "responsible": "Bob",
                "action": "Approve now",
                "action_label": "Approve",
                "action_url": "/approve/",
            }
        },
    )
    assert "Next in charge:" in html_act
    assert "Waiting for" not in html_act


@pytest.mark.django_db
def test_t5_04_process_execution_date_overflow_full_stack_html_drf_mcp(
    unit, user_factory, e2e_mcp_key_factory
):
    """Extreme/invalid date query bounds never raise OverflowError/ValueError 500 across HTML, DRF, or MCP."""
    ensure_access_catalog()
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="t5_proc_exec")
    today = timezone.localdate()
    default_start = today - timedelta(days=89)

    # Exact boundary matrix in _period(): 0001-03-30 overflows, 0001-03-31 is the first valid end date.
    assert _period(RequestFactory().get("/", {"end": "0001-01-01"}))[:2] == (default_start, today)
    assert _period(RequestFactory().get("/", {"end": "0001-03-30"}))[:2] == (default_start, today)
    s_min, e_min, f_min = _period(RequestFactory().get("/", {"end": "0001-03-31"}))
    assert (s_min, e_min, f_min.is_valid()) == (date(1, 1, 1), date(1, 3, 31), True)
    s_max, e_max, f_max = _period(RequestFactory().get("/", {"end": "9999-12-31"}))
    assert (s_max, e_max, f_max.is_valid()) == (date(9999, 10, 3), date(9999, 12, 31), True)

    adversarial_queries = [
        {"end": "0001-01-01"},
        {"end": "0001-03-30"},
        {"end": "0001-03-31"},
        {"end": "9999-12-31"},
        {"start": "9999-12-31", "end": "0001-01-01"},
        {"end": "2026-02-30"},
        {"end": "not-a-date"},
    ]

    html_client = Client()
    html_client.force_login(actor)
    api_client = APIClient()
    api_client.force_authenticate(user=actor)
    _key, raw_mcp = e2e_mcp_key_factory(actor, allow_write=False)

    for params in adversarial_queries:
        r_html = html_client.get(reverse("management:process-monitoring"), params, follow=True)
        assert r_html.status_code == 200, f"HTML overview failed for {params}: {r_html.status_code}"

        r_detail = html_client.get(
            reverse("management:process-monitoring-detail", args=["guiding-documents"]), params, follow=True
        )
        assert r_detail.status_code == 200, f"HTML detail failed for {params}: {r_detail.status_code}"

        r_api = api_client.get("/api/v1/portfolio/processes/monitoring/", params)
        assert r_api.status_code == 200, f"DRF overview failed for {params}: {r_api.status_code}"

        r_api_det = api_client.get("/api/v1/portfolio/processes/monitoring/guiding-documents/", params)
        assert r_api_det.status_code == 200, f"DRF detail failed for {params}: {r_api_det.status_code}"

    # Verify MCP get on exact overflow boundary, upper boundary, and valid boundary.
    for end_val in ("0001-03-30", "0001-03-31", "9999-12-31", "not-a-date"):
        mcp_resp = mcp_rpc_call(
            html_client,
            raw_mcp,
            "tools/call",
            {
                "name": "get",
                "arguments": {
                    "path": "portfolio/processes/monitoring/guiding-documents/",
                    "query": {"end": end_val},
                },
            },
        )
        assert mcp_resp.status_code == 200
        rpc_body = mcp_resp.json()
        assert "error" not in rpc_body
        assert rpc_body["result"].get("isError") is not True, f"MCP error for end={end_val}: {rpc_body}"


@pytest.mark.django_db
def test_t5_05_supplier_list_live_html_data_label_and_css_token_hygiene(repo_root: Path, unit, user_factory):
    """Live supplier-list HTML includes data-label on legal_name; all templates/JS/CSS var(--gov-*) tokens exist."""
    ensure_access_catalog()
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit, username="t5_sup_mgr")
    Supplier.objects.create(
        legal_name="Adversarial Supplier LLC",
        trade_name="AdvSup",
    )

    client = Client()
    client.force_login(actor)
    resp = client.get(reverse("management:supplier-list"), follow=True)
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "Adversarial Supplier LLC" in body
    assert 'data-label="Legal name"' in body

    # Scan ALL templates/, static/js/, frontend/, static/css/ for var(--gov-*) tokens.
    tokens_text = (repo_root / "frontend/tokens.css").read_text(encoding="utf-8")
    defined = set(re.findall(r"(--gov-[\w-]+)\s*:", tokens_text))
    defined |= {"--gov-topbar-height", "--gov-topbar-occlusion"}
    gov_var_re = re.compile(r"var\(\s*(--gov-[\w-]+)")
    missing_tokens: list[str] = []
    for folder, pattern in (
        ("frontend", "*.css"),
        ("static/css", "*.css"),
        ("static/js", "*.js"),
        ("templates", "*.html"),
    ):
        for path in sorted((repo_root / folder).rglob(pattern)):
            text = path.read_text(encoding="utf-8")
            for m in gov_var_re.finditer(text):
                if m.group(1) not in defined:
                    missing_tokens.append(f"{path.relative_to(repo_root)}:{m.group(1)}")
    assert missing_tokens == []

    # Confirm zero legacy Bootstrap-era standalone classes across templates/ and static/js/.
    class_attr_re = re.compile(r'class="([^"]+)"')
    forbidden_classes = {"small", "spinner-border", "form-text", "text-warning-emphasis", "ui-help"}
    legacy_hits: list[str] = []
    for folder, pattern in (("templates", "*.html"), ("static/js", "*.js")):
        for path in sorted((repo_root / folder).rglob(pattern)):
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                for m in class_attr_re.finditer(line):
                    tokens = set(m.group(1).split())
                    bad = tokens & forbidden_classes
                    if bad:
                        legacy_hits.append(f"{path.relative_to(repo_root)}:{idx}:{sorted(bad)}")
    assert legacy_hits == []


@pytest.mark.django_db
def test_t5_06_grc_work_decision_links_and_archive_role_holder_lifecycle(unit, user_factory):
    """ComplianceFinding PENDING Q works cleanly across unowned, vacant seat, occupied seat, role holder, and archive."""
    ensure_access_catalog()
    assert isinstance(PENDING["compliance.compliancefinding"], Q)
    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="t5_grc_mgr")
    occupant = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="t5_grc_occ")
    today = timezone.localdate()

    program = ComplianceProgram.objects.create(
        code="PRG-T5-GRC",
        name="T5 GRC Program",
        unit=unit,
    )
    engagement = create_external_audit_engagement(
        program=program,
        actor=manager,
        reference="AUD-T5-01",
        title="T5 External Audit",
        audit_firm="Audit Office",
        scope="Scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=manager,
        reference="REL-T5-01",
        title="T5 Report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("t5.pdf", _minimal_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-T5-01",
        title="T5 Finding",
        description="Needs resolution",
        severity=FindingSeverity.HIGH,
        response_due_date=today + timedelta(days=5),
    )

    sync_owner_task(finding, manager)
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:grc-pending")
    assert task.status == TaskStatus.TODO
    assert close_stale() == 0

    # attach_decision_tasks must accept Q-valued PENDING without TypeError.
    TaskPoolPolicy.objects.create(
        unit=unit,
        required_capability_id=task.required_capability_id,
        self_claim_enabled=True,
        configured_by=manager,
    )
    decision_rows = [row_fn(item) for qs, _uf, row_fn in decision_sources(manager) for item in qs]
    linked = attach_decision_tasks(manager, decision_rows, [task])
    assert task.pk in linked

    # Assign to vacant position -> still pending across close_stale().
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="T5-POS", name="T5 Lead")
    pos = save_position(Position(unit=unit, career_position=career, occupant=None))
    pos_holder = holder_for(position=pos)
    assign(finding, "owner", holder=pos_holder)
    finding.save()
    assert close_stale() == 0

    # Occupy position -> closes stale pending task cleanly.
    pos.occupant = occupant
    save_position(pos)
    assert close_stale() == 1
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE

    # Vacate position via save_position() must NOT raise IntegrityError.
    pos.occupant = None
    save_position(pos)

    # Re-create pending finding, assign role holder, verify close_stale closes it.
    finding2 = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-T5-02",
        title="T5 Role Finding",
        description="Role holder test",
        severity=FindingSeverity.MEDIUM,
        response_due_date=today + timedelta(days=5),
    )
    sync_owner_task(finding2, manager)
    task2 = Task.objects.get(source_key=f"compliance.compliancefinding:{finding2.pk}:grc-pending")
    role_holder = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    assign(finding2, "owner", holder=role_holder)
    finding2.save()
    assert close_stale() == 1
    task2.refresh_from_db()
    assert task2.status == TaskStatus.DONE

    # Unowned finding in archived program terminates its pending task cleanly.
    finding3 = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-T5-03",
        title="T5 Archive Finding",
        description="Archive test",
        severity=FindingSeverity.LOW,
        response_due_date=today + timedelta(days=5),
    )
    sync_owner_task(finding3, manager)
    task3 = Task.objects.get(source_key=f"compliance.compliancefinding:{finding3.pk}:grc-pending")
    archiver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="t5_grc_archiver")
    archive_program(program, actor=archiver, reason="T5 archive verification")
    task3.refresh_from_db()
    assert task3.status == TaskStatus.CANCELLED


@pytest.mark.django_db
def test_t5_07_audit_and_job_requeue_atomic_rollback_and_request_id_fuzz(user_factory):
    """Invalid request_id types/strings are rejected atomically without mutating jobs or breaking the audit hash chain."""
    actor = user_factory(role=Role.ADMIN, username="t5_job_admin")
    job = BackgroundJob.objects.create(
        job_type="noop_t5",
        payload={},
        status=JobStatus.DEAD,
        last_error="previous failure",
    )

    for bad_req_id in (12345, True, b"raw-bytes", ["list"], "not-a-uuid", "   "):
        with pytest.raises(ValidationError):
            AuditEvent.append(
                actor=actor,
                action="t5.invalid",
                object_type="BackgroundJob",
                object_id=str(job.pk),
                request_id=bad_req_id,
            )
        with pytest.raises(ValidationError):
            job.requeue(actor=actor, reason="Adversarial invalid request_id", request_id=bad_req_id)
        job.refresh_from_db()
        assert job.status == JobStatus.DEAD

    # Valid non-canonical UUID formats (hex, braced, URN) normalize cleanly and preserve hash chain.
    raw_uuid = uuid.uuid4()
    for variant in (raw_uuid.hex, f"{{{raw_uuid}}}", raw_uuid.urn):
        ev = AuditEvent.append(
            actor=actor,
            action="t5.valid_uuid",
            object_type="BackgroundJob",
            object_id=str(job.pk),
            request_id=variant,
        )
        assert str(ev.request_id) == str(raw_uuid)

    job.requeue(actor=actor, reason="Valid requeue after fuzz", request_id=raw_uuid.hex)
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    result = verify_chain()
    assert result["status"] == "ok"


def test_t5_08_glpi_and_operational_ingestion_adversarial_payloads():
    """Adversarial GLPI external IDs, follow-up payloads, and integer bounds are rejected cleanly."""
    # _normalize_external_id: valid int/str vs path traversal / bool / blank.
    assert _normalize_external_id(0) == "0"
    assert _normalize_external_id(" 777 ") == "777"
    for bad in ("../users", "1/2", True, False, None, "", "   ", {"id": 1}):
        assert _normalize_external_id(bad) == ""

    # _followup_id: dict and list[dict] valid cases vs adversarial inputs.
    assert _followup_id({"id": 0}) == "0"
    assert _followup_id([{"id": " 42 "}]) == "42"
    for bad_payload in ({}, [], {"id": True}, {"id": "../etc"}, [{"id": ""}], "42", None):
        with pytest.raises(GLPIError):
            _followup_id(bad_payload)

    # PostgreSQL smallint/integer bounds for priority and delay_minutes.
    assert _parse_priority(0) == 0
    assert _parse_priority(32_767) == 32_767
    for bad_prio in (-1, 32_768, True, "abc", 1.5):
        with pytest.raises(ValidationError):
            _parse_priority(bad_prio)

    assert _parse_delay_minutes(0) == 0
    assert _parse_delay_minutes(61) == 2
    for bad_delay in (-1, True, "bad", (2_147_483_647 + 1) * 60):
        with pytest.raises(ValidationError):
            _parse_delay_minutes(bad_delay)


@pytest.mark.django_db
def test_t5_09_guiding_document_api_sod_and_atomic_delete_409_rollback(user_factory):
    """DRF GuidingDocumentRevision submit/reassign enforces author SoD and 409 ProtectedError leaves no EDIT audit."""
    ensure_access_catalog()
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username="t5_gd_author")
    coauthor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username="t5_gd_coauthor")
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username="t5_gd_reviewer")

    body = GovernanceBody.objects.create(code="GOV-T5", name="T5 Governance Board")
    doc = GuidingDocument.objects.create(
        code="GD-T5-01",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        unit=None,
        owner=author,
    )
    rev = GuidingDocumentRevision.objects.create(
        document=doc,
        revision=1,
        title="T5 Guiding Plan",
        summary="T5 summary",
        approval_body=body,
        effective_from=timezone.localdate(),
        effective_to=timezone.localdate() + timedelta(days=365),
        created_by=author,
    )
    record_transition(rev, author, "CREATE")
    record_transition(rev, coauthor, "EDIT")

    api = APIClient()
    api.force_authenticate(user=author)

    # Cannot submit to self or co-author.
    for blocked in (author, coauthor):
        r_bad = api.post(
            f"/api/v1/governance/guiding-documents/revisions/{rev.pk}/submit/",
            {"reviewer": blocked.pk},
            format="json",
        )
        assert r_bad.status_code == 400

    # Create theme + objective version referencing theme -> deleting theme returns 409 without recording EDIT.
    theme = InstitutionalTheme.objects.create(
        document_revision=rev,
        code="TH-T5",
        title="Theme T5",
        description="Theme T5 description",
    )
    obj = InstitutionalObjective.objects.create(document=doc, code="OBJ-T5")
    InstitutionalObjectiveVersion.objects.create(
        document_revision=rev,
        objective=obj,
        theme=theme,
        title="Objective T5 v1",
        description="Objective T5 description",
        expected_outcome="Objective T5 expected outcome",
    )
    edit_filter = {
        "object_type": "governance.guidingdocumentrevision",
        "object_id": str(rev.pk),
        "action": "WORKFLOW_EDIT",
    }
    before_edits = AuditEvent.objects.filter(**edit_filter).count()
    r_del = api.delete(f"/api/v1/governance/guiding-documents/themes/{theme.pk}/")
    assert r_del.status_code == 409
    assert AuditEvent.objects.filter(**edit_filter).count() == before_edits

    # Submitting to an independent reviewer succeeds.
    r_ok = api.post(
        f"/api/v1/governance/guiding-documents/revisions/{rev.pk}/submit/",
        {"reviewer": reviewer.pk},
        format="json",
    )
    assert r_ok.status_code == 200


@pytest.mark.django_db
def test_t5_10_admin_readonly_error_remapping_and_locked_itprocess_owner_holder(unit, user_factory):
    """Locked ITProcess admin locks owner_holder and remaps read-only field ValidationErrors onto non-field errors."""
    ensure_access_catalog()
    owner_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="t5_adm_owner")
    updater = user_factory(role=None, username="t5_adm_updater")
    updater.is_staff = True
    updater.save(update_fields=["is_staff"])
    role = AccessRole.objects.create(code="T5_PROC_EDIT", name="T5 Proc Edit")
    role.capabilities.set(["portfolio.processes.read", "portfolio.processes.update"])
    RoleAssignment.objects.create(user=updater, role=role, unit=unit)

    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="T5-ADM-POS", name="T5 Analyst")
    pos = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=owner_user))
    proc = make_process(unit, owner_user, owner_holder=holder_for(position=pos))
    cycle = ProcessCycle.objects.create(
        process=proc,
        unit=unit,
        owner=owner_user,
        created_by=owner_user,
        title="T5 Cycle",
        problem="Problem",
        expected_outcome="Outcome",
        due_date=timezone.localdate() + timedelta(days=14),
    )
    rev = ProcessModelRevision.objects.create(
        cycle=cycle,
        purpose="TO_BE",
        title="T5 Rev",
        xml="<bpmn:definitions />",
        created_by=owner_user,
        edited_by=owner_user,
        state="APPROVED",
    )
    ProcessDeployment.objects.create(
        revision=rev,
        process=proc,
        graph={"nodes": {}, "flows": []},
        digest="a" * 64,
    )

    assert not can_change_owner(updater, proc)
    proc_admin = admin.site._registry[ITProcess]
    req = RequestFactory().get("/admin/")
    req.user = updater
    readonly = proc_admin.get_readonly_fields(req, proc)
    assert "owner" in readonly
    assert "owner_holder" in readonly
    assert "unit" in readonly

    # Verify ReadOnlyErrorsForm remaps a ValidationError targeting readonly field "owner_holder" without ValueError.
    form_cls = proc_admin.get_form(req, proc)
    form = form_cls(data={}, instance=proc)
    form.is_valid()
    assert "owner_holder" not in form.fields
    form._update_errors(ValidationError({"owner_holder": ["Locked holder error"]}))
    assert "Locked holder error" in form.non_field_errors()


@pytest.mark.django_db
def test_t5_11_nul_byte_and_mcp_denied_prefix_adversarial_security(
    unit, other_unit, user_factory, e2e_mcp_key_factory
):
    """NulQueryMiddleware rejects NUL bytes; MCP blocks read-only writes and denied security/integration prefixes."""
    ensure_access_catalog()
    admin_user = user_factory(role=Role.ADMIN, unit=None, username="t5_sec_admin")
    unit_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="t5_sec_mgr")
    client = Client()
    client.force_login(unit_mgr)

    # NUL byte in query string must be rejected with 400 on both HTML and DRF API.
    assert client.get("/management/suppliers/?q=abc%00def").status_code == 400
    assert client.get("/api/v1/portfolio/processes/monitoring/?end=2026-01-01%00").status_code == 400

    # Read-only MCP key must be refused on write tool.
    _ro_tok, ro_raw = e2e_mcp_key_factory(unit_mgr, allow_write=False)
    ro_resp = mcp_rpc_call(
        client,
        ro_raw,
        "tools/call",
        {
            "name": "write",
            "arguments": {
                "method": "POST",
                "path": "portfolio/processes/",
                "data": {"name": "Blocked"},
            },
        },
    )
    assert ro_resp.status_code == 200
    ro_json = ro_resp.json()
    assert ro_json.get("error") or ro_json["result"].get("isError") is True
    assert "Use a path below" not in json.dumps(ro_json)

    # Write-enabled ADMIN MCP key must still be blocked on denied prefixes (settings/, integrations/).
    _rw_tok, rw_raw = e2e_mcp_key_factory(admin_user, allow_write=True)
    for denied in ("settings/roles/", "integrations/glpi/"):
        denied_resp = mcp_rpc_call(
            client,
            rw_raw,
            "tools/call",
            {"name": "get", "arguments": {"path": denied}},
        )
        assert denied_resp.status_code == 200
        d_json = denied_resp.json()
        assert d_json.get("error") or d_json["result"].get("isError") is True
        assert "Use a path below" not in json.dumps(d_json)

    # Cross-unit write isolation: unit_mgr (scoped to `unit`) cannot create a process in `other_unit`.
    api = APIClient()
    api.force_authenticate(user=unit_mgr)
    r_cross = api.post(
        "/api/v1/portfolio/processes/",
        {
            "unit": other_unit.pk,
            "code": "PROC-T5-IDOR",
            "name": "Unauthorized Cross Unit",
        },
        format="json",
    )
    assert r_cross.status_code in (400, 403)


def test_t5_12_locale_catalog_runtime_parity_and_reviewed_sources_ast_integrity(
    repo_root: Path, tmp_path: Path
):
    """All .po/.mo catalogs have zero untranslated/fuzzy entries and byte-for-byte msgfmt parity; reviewed_sources match live AST."""
    msgfmt = shutil.which("msgfmt")
    assert msgfmt, "msgfmt binary is required for locale parity verification"
    catalogs = {}
    has_all_mo = True
    for loc in ("en_GB", "es", "pt_BR"):
        po_path = repo_root / f"locale/{loc}/LC_MESSAGES/django.po"
        mo_path = repo_root / f"locale/{loc}/LC_MESSAGES/django.mo"
        with po_path.open("rb") as fh:
            po_cat = read_po(fh)
        catalogs[loc] = po_cat
        untranslated = [m.id for m in po_cat if m.id and not m.string]
        fuzzy = [m.id for m in po_cat if m.id and m.fuzzy]
        assert untranslated == [], f"{loc} has untranslated entries: {untranslated[:5]}"
        assert fuzzy == [], f"{loc} has fuzzy entries: {fuzzy[:5]}"
        compiled_mo = tmp_path / f"{loc}.mo"
        subprocess.run(
            [msgfmt, "--check-format", "-o", str(compiled_mo), str(po_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        if mo_path.is_file():
            assert mo_path.read_bytes() == compiled_mo.read_bytes(), f"{loc} .mo catalog drifted from .po"
        else:
            has_all_mo = False

    # Runtime gettext spot checks when compiled .mo catalogs are present (CI & release_check run compilemessages);
    # otherwise verify the translated entries directly in the .po catalogs.
    if has_all_mo:
        with translation.override("pt-br"):
            assert translation.gettext("The process owner must be a person or a position, not a role.") != (
                "The process owner must be a person or a position, not a role."
            )
        with translation.override("es"):
            assert translation.gettext("No items on this stage are currently available to deactivate.") != (
                "No items on this stage are currently available to deactivate."
            )
        with translation.override("en-gb"):
            assert translation.gettext("Attach the evidence file.") == "Attach the evidence file."
    else:
        assert (
            catalogs["pt_BR"]["The process owner must be a person or a position, not a role."].string
            != "The process owner must be a person or a position, not a role."
        )
        assert (
            catalogs["es"]["No items on this stage are currently available to deactivate."].string
            != "No items on this stage are currently available to deactivate."
        )
        assert catalogs["en_GB"]["Attach the evidence file."].string == "Attach the evidence file."

    # Live AST SHA-256 verification of all entries in reviewed_sources.json.
    reviewed = json.loads(REVIEWED.read_text(encoding="utf-8"))
    assert len(reviewed) >= 54
    mismatches = []
    for proc_key, entries in reviewed.items():
        for src, recorded_digest in entries.items():
            live_digest = source_digest(src)
            if live_digest != recorded_digest:
                mismatches.append(f"{proc_key}:{src}")
    assert mismatches == [], f"Stale reviewed_sources digests: {mismatches}"
