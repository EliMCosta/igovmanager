"""Regenerate the illustrated tutorial with GOVTIC_COMPLIANCE_TUTORIAL=1."""

import base64
import json
import os
import subprocess
from datetime import timedelta
from html import escape

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram, ComplianceReport, ConformityResult, ControlTest, SCFControl
from compliance.services.programs import activate_baseline
from compliance.services.reports import generate_report
from core.models import AccessRole, Capability, Role, RoleAssignment
from tests.support.compliance import catalog_factory as catalog_factory
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.paths import REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.risk_governance import create_risk as create_risk


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_regenerate_compliance_tutorial(request, tmp_path, settings):
    live_server = request.getfixturevalue("live_server")
    factory = request.getfixturevalue("user_factory")
    catalog = request.getfixturevalue("catalog_factory")
    unit = request.getfixturevalue("unit")
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    roles = {
        "bruno": (Role.GOVERNANCE_MANAGER, "bruno.governanca"),
        "diego": (Role.SERVICE_ARCHITECT, "diego.arquiteto"),
        "carla": (Role.COMPLIANCE_MANAGER, "carla.conformidade"),
        "hugo": (Role.AUDITOR, "hugo.auditor"),
    }
    users = {key: factory(role=role, unit=unit, username=name) for key, (role, name) in roles.items()}
    RoleAssignment.objects.create(user=users["diego"], role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk_reader = AccessRole.objects.create(code="TUTORIAL_RISK_READER", name="Read risks for audit triage")
    risk_reader.capabilities.add(Capability.objects.get(code="governance.strategy.read"))
    RoleAssignment.objects.create(user=users["carla"], role=risk_reader, unit=unit)
    sessions = {}
    for key, user in users.items():
        client = Client()
        client.force_login(user)
        sessions[key] = client.cookies["sessionid"].value
    release, sample_control, _ = catalog(version="tutorial")
    control = SCFControl.objects.create(
        release=release,
        domain=sample_control.domain,
        code="DEMO-ACESSO",
        title="Access review (training control)",
        description="Review authorizations and remove improper permissions.",
        question="Are the accesses authorized?",
        cadence=sample_control.cadence,
        weight=5,
        maturity_criteria=sample_control.maturity_criteria,
        content_hash="d" * 64,
    )
    program = ComplianceProgram.objects.create(code="DEMO-TIC", name="ICT compliance — tutorial", unit=unit)
    baseline, item = configured_baseline(program, release, control, users["diego"])
    plan_execution(baseline=baseline)
    activate_baseline(baseline, users["bruno"])
    procedure = ControlTest.objects.create(
        program_control=item,
        name="Check authorized accesses",
        objective="Confirm the authorization of each account in the sample",
        procedure="Check ten accounts against the list of current authorizations",
        expected_result="Ten authorized accounts, with no excess permissions",
    )
    from tests.support.procedure_helpers import approve_test

    approve_test(procedure)
    risk = create_risk(
        unit,
        users["bruno"],
        code="DEMO-RISCO-01",
        title="Unauthorized access to systems and data",
        description="Excess permissions allow improper access.",
        treatment_plan="Review permissions and monitor the residual exposure.",
    )
    root = REPO_ROOT
    output = tmp_path / "tutorial"
    output.mkdir()
    setup = {
        "baseURL": live_server.url,
        "sessions": sessions,
        "diego": str(users["diego"].pk),
        "carla": str(users["carla"].pk),
        "today": timezone.localdate().isoformat(),
        "due": (timezone.localdate() + timedelta(days=10)).isoformat(),
        "risk": str(risk.pk),
        "campaignCreate": reverse("compliance:campaign-create", args=[program.pk]) + f"?control={item.pk}",
        "auditCreate": reverse("compliance:external-audit-engagement-create", args=[program.pk]),
        "reports": reverse("compliance:report-list"),
    }
    (tmp_path / "setup.json").write_text(json.dumps(setup))

    def record(phase):
        result = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--security-opt",
                "label=disable",
                "--network",
                "host",
                "-v",
                f"{root}:/app:ro",
                "-v",
                f"{tmp_path}:/fixtures:ro",
                "-v",
                f"{output}:/screenshots",
                "-w",
                "/app",
                "-e",
                "NODE_PATH=/work/node_modules",
                os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
                "node",
                "tests/acceptance/compliance-tutorial.browser.cjs",
                phase,
            ],
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout)

    record("internal")
    assert ComplianceReport.objects.count() == 2
    for report in ComplianceReport.objects.all():
        report = generate_report(report)
        assert report.snapshot["results"][0]["result"] == ConformityResult.CONFORMS
        (output / f"compliance-result.{report.format.lower()}").write_bytes(report.file.read())
    record("external")
    render_tutorial(output, setup["today"])
    record("document")
    # Publish only after every browser step and both exports have succeeded.
    destination = root / "artifacts" / "tests" / "compliance-tutorial"
    destination.mkdir(parents=True, exist_ok=True)
    for file in output.iterdir():
        if file.suffix in {".html", ".png", ".csv", ".pdf"}:
            (destination / file.name).write_bytes(file.read_bytes())
    for file in destination.glob("[0-9][0-9].png"):
        if not (output / file.name).exists():
            file.unlink()


def render_tutorial(output, date):
    steps = json.loads((output / "steps.json").read_text())
    assert len(steps) == 23

    def data_uri(path, mime):
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()

    body = []
    for index, step in enumerate(steps, 1):
        if index in {1, 11}:
            title = (
                "Assessment, correction and reassessment"
                if index == 1
                else "External audit — when applicable"
            )
            body.append(f'<h2 id="{"internal" if index == 1 else "external"}">{title}</h2>')
        src = data_uri(output / step["image"], "image/png")
        body.append(f'''<article id="step-{index}" class="step">
<div class="step-head"><span class="number">{index:02}</span><div><span class="persona">{escape(step["persona"])}</span><h3>{escape(step["title"])}</h3></div>
<label><input type="checkbox" data-step="{index}"> Checked</label></div>
<p>{escape(step["text"])}</p><details><summary>View application screenshot</summary>
<figure><img loading="lazy" src="{src}" alt="{escape(step["title"])}"><figcaption>Real screenshot · {escape(step["persona"])} · {date}</figcaption></figure></details></article>''')
    downloads = " ".join(
        f'<a class="button" download="compliance-result.{ext}" href="{data_uri(output / f"compliance-result.{ext}", mime)}">Download {ext.upper()}</a>'
        for ext, mime in [("csv", "text/csv"), ("pdf", "application/pdf")]
    )
    html = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>iGovManager — simplified compliance tutorial</title><style>
:root{font-family:system-ui,sans-serif;color:#182c3f;background:#f1f5f8;line-height:1.65}*{box-sizing:border-box}body{margin:0}header{background:#123c50;color:white;padding:48px max(24px,calc((100% - 1120px)/2))}h1{font-size:clamp(28px,4vw,44px);line-height:1.2}h2{margin-top:40px}h3{margin:0;font-size:21px}main,nav{max-width:1120px;margin:auto;padding:24px}nav{display:flex;gap:20px;flex-wrap:wrap}a{color:#075d78}header p{max-width:850px}.notice,.step{background:white;border:1px solid #d5e1e7;border-radius:12px;padding:24px;margin-bottom:22px}.notice{border-left:5px solid #087f8c}.step-head{display:flex;gap:16px;align-items:center}.step-head label{margin-left:auto;white-space:nowrap;font-size:14px}.number{background:#e4f3f4;color:#096579;font-size:25px;font-weight:700;padding:8px 14px;border-radius:10px}.persona{font-size:13px;font-weight:700;color:#4a6875}figure{margin:16px 0 0}img{width:100%;height:auto;border:1px solid #c8d5db}figcaption{font-size:13px;color:#526875}summary{cursor:pointer;color:#075d78;font-weight:600}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px;border-bottom:1px solid #d5e1e7;vertical-align:top}.ui-table{overflow:auto}.button,button{display:inline-block;border:0;background:#075d78;color:white;padding:10px 18px;border-radius:6px;cursor:pointer;font:inherit;text-decoration:none;margin:6px 6px 6px 0}footer{padding:24px;text-align:center;color:#526875}.flow{display:flex;flex-wrap:wrap;gap:10px;list-style:none;padding:0}.flow li{background:#e4f3f4;padding:10px 16px;border-radius:6px}.flow li+li:before{content:'→ ';color:#087f8c}@media(max-width:600px){main,nav{padding:16px}.step,.notice{padding:16px}.step-head{flex-wrap:wrap}.step-head label{margin-left:0}th,td{padding:8px}}@media print{header{background:white;color:#182c3f;padding:0}nav,button,.step-head label{display:none}body{background:white}.step{break-inside:avoid}main{padding:0}details{display:block}h2{break-before:page}}
</style></head><body><header><p>GOVTIC · ILLUSTRATED GUIDE</p><h1>Compliance management with less back and forth</h1>
<p>10 steps to assess, correct, reassess and review results. The external audit has its own 13-step walkthrough, used when there is an external request.</p>
<p>Updated on DATE · 23 new screenshots · same responsibilities and independent review</p></header>
<nav aria-label="Contents"><a href="#preparation">Preparation and roles</a><a href="#internal">Main flow</a><a href="#external">External audit</a><a href="#exceptions">Optional situations</a><a href="#files">Reports</a></nav><main>
<section id="preparation" class="notice"><h2 style="margin-top:0">Before you start</h2><p>Use a program with an active baseline, execution planning and defined owners. Register the applicable tests before the campaign. This guide starts with these prerequisites prepared.</p>
<p>The screenshots were retaken in a real application with an isolated demonstration database. The DEMO-TIC program, the DEMO-ACESSO training control and the DEMO-RISCO-01 risk are fictitious. The profiles reproduce the roles of the previous tutorial. Sign in to your environment with the matching account; the temporary records in the screenshots are not links to production or to the acceptance stack.</p>
<p>All images and reports are embedded in this HTML for offline reading. Open “View application screenshot” in each step. The “Checked” marks are personal and saved only in this browser.</p></section>
<div class="ui-table"><table><thead><tr><th>Illustrated profile</th><th>Retained responsibility</th></tr></thead><tbody>
<tr><td>bruno.governanca</td><td>Organize campaigns and reassessments; follow risk registration and treatment.</td></tr>
<tr><td>diego.arquiteto</td><td>Run tests and prepare evidence and responses. In this example, also the control Owner and the executor of the actions. Assigning an action to someone else does not transfer the Owner's accountability.</td></tr>
<tr><td>carla.conformidade</td><td>Review independently, route corrections and coordinate diligences, deadlines and external submission records.</td></tr>
<tr><td>hugo.auditor</td><td>Consult records and evidence in read-only mode, without executing or approving management actions.</td></tr></tbody></table></div>
<ol class="flow" aria-label="Main flow"><li>Plan</li><li>Assess and provide evidence</li><li>Review and route</li><li>Correct</li><li>Reassess</li><li>Export and consult</li></ol>
<section class="notice"><strong>What became simpler</strong><p>The previous walkthrough had 45 steps and included returns and extensions in the normal path. This one has 23 illustrated steps, with those situations separated below. The count organizes learning; it is not a measurement of clicks or time saved.</p><p>The combined operations are real: save the assessment with evidence and submit; approve while routing the first action; attach proof and complete; open a reassessment with the selected control; request PDF and CSV together. Review decisions remain human and independent.</p></section>
BODY
<section id="exceptions" class="notice"><h2 style="margin-top:0">Optional situations — use only when needed</h2>
<p><strong>Pausing the assessment:</strong> use “Save draft” to continue later. If submission requirements are missing, complete the pending items shown. An invalid file must be fixed before saving.</p>
<p><strong>Test not linked yet:</strong> in the assessment detail, add an existing test or register it with an authorized profile and then link it. Every executed test needs Pass or Fail.</p>
<p><strong>Missing risk:</strong> save the draft and ask the risk manager to register it. Anyone with permission can use “Register new risk”. Return to the assessment and select the record: writing the name in the justification does not create the link.</p>
<p><strong>Return:</strong> Carla gives the reason and returns only if there is a problem. Diego complements the assessment or prepares a new version of the response and submits again. Do not return an item just to complete the walkthrough.</p>
<p><strong>Insufficient deadline:</strong> in the finding or diligence, use “Request extension” and give the new deadline and justification. The second line decides, by a person other than the requester. The current deadline changes only after approval. Decide a pending diligence extension before recording the external submission.</p>
<p><strong>Correction planned later:</strong> the routing fields in the review are optional and depend on the coordination permission. You can approve the assessment and later use “Owner and deadlines” and “Add action” in the finding. Other actions remain available; deadlines must respect the current limit of the finding.</p>
<p><strong>Work in progress:</strong> “Start action” lets you track execution, but it is optional. When done, attach the proof and complete. Completion requires evidence and a completion text.</p>
<p><strong>Failed export:</strong> the list refreshes automatically while a generation is pending. Check the status and error shown; request again after fixing the cause.</p></section>
<section class="notice"><h2 style="margin-top:0">How to read the result</h2><p>Approving an assessment confirms the recorded analysis: a partially conforming assessment remains partially conforming. The campaign ends when its assessments are approved. Completing the action does not turn the previous result into Conforms.</p><p>The finding preserves the original observation and has no closing or reopening steps. The later situation is proven by a new assessment and a new review. The risk remains under monitoring in the central risk register.</p><p>Closing the audit is administrative: it requires a received report, closed diligences and formal responses sent. Actions and risk monitoring may continue after that closing. The “Reassess this control” shortcut is shown in the internal finding, which has an originating assessment.</p></section>
<section id="files" class="notice"><h2 style="margin-top:0">Reports from this run</h2><p>PDF and CSV of the reassessment campaign, after the Conforms result was approved. They were generated by the application report service and the downloads were checked in the browser.</p>DOWNLOADS</section>
<button id="expand" type="button">Open all screenshots</button><button id="print" type="button">Print / save guide as PDF</button><button id="reset" type="button">Clear marks</button>
</main><footer>iGovManager · Tutorial updated · DATE</footer><script>
const key='govtic-tutorial-compliance-v2';let saved={};try{saved=JSON.parse(localStorage.getItem(key)||'{}')}catch{};document.querySelectorAll('[data-step]').forEach(input=>{input.checked=!!saved[input.dataset.step];input.addEventListener('change',()=>{saved[input.dataset.step]=input.checked;try{localStorage.setItem(key,JSON.stringify(saved))}catch{}})});document.querySelector('#reset').onclick=()=>{saved={};try{localStorage.removeItem(key)}catch{};document.querySelectorAll('[data-step]').forEach(input=>input.checked=false)};const expand=()=>document.querySelectorAll('details').forEach(item=>item.open=true);document.querySelector('#expand').onclick=expand;document.querySelector('#print').onclick=()=>{expand();window.print()};window.addEventListener('beforeprint',expand);
</script></body></html>"""
    (output / "index.html").write_text(
        html.replace("DATE", date).replace("BODY", "\n".join(body)).replace("DOWNLOADS", downloads)
    )
