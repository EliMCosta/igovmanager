"""Opaque-box Tier 2 (boundary, corner, and negative) E2E tests for Features #15 and #16."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest
from django.db import DatabaseError
from django.template import Context, Template, TemplateSyntaxError, loader
from django.test import override_settings
from django.urls import reverse

from compliance.models import ComplianceFinding, ComplianceProgram
from core.models import AccessRole, GovernanceSettings, ModuleConfiguration, Role
from governance.models import (
    ExportFormat,
    ExportRequest,
    ExportStatus,
    GovernanceRisk,
    ImportBatch,
    ImportStatus,
    NodeKind,
    ReferenceValue,
    ReferenceValueKind,
    RiskFactor,
    RiskFactorRole,
    RiskFactorSource,
    RiskResponse,
    TopologyNode,
)
from governance.templatetags.igovmanager import (
    ACTION_ICON_PATHS,
    action_icon,
    initials,
    localized_date,
    record_code,
    status_class,
)
from work.models import (
    Project,
    ProjectApproach,
    ProjectManagerRole,
    ProjectStatus,
    Task,
    TaskStatus,
    TaskStructure,
)
from work.scrum_models import Sprint, SprintState

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_ROOTS = (
    REPO_ROOT / "templates",
    REPO_ROOT / "core" / "templates",
    REPO_ROOT / "governance" / "templates",
)


def _require_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js runtime not installed in test environment.")


def _require_node_module(name: str) -> None:
    _require_node()
    if not (REPO_ROOT / "node_modules" / name).exists():
        pytest.skip(f"{name} node_module not installed in test environment.")


def _run_playwright(js_body: str, *, timeout: int = 45) -> dict:
    _require_node_module("@playwright/test")
    script = f"""
import {{ chromium }} from '@playwright/test';
const browser = await chromium.launch();
try {{
  const page = await browser.newPage();
  const pageErrors = [];
  page.on('pageerror', err => pageErrors.push(err.message));
  const result = await (async () => {{
{js_body}
  }})();
  console.log(JSON.stringify({{ pageErrors, result }}));
}} finally {{
  await browser.close();
}}
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-"],
        input=script,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, f"Playwright failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["pageErrors"] == [], f"Uncaught page errors: {payload['pageErrors']}"
    return payload["result"]


# ---------------------------------------------------------------------------
# Feature #15 — Frontend Build, Design Tokens & Client JS (Tier 2)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_t2_15_01_compact_density_print_media_and_blocked_local_storage():
    """theme.js survives blocked localStorage, compact density shrinks controls, and print media resets dark surfaces."""
    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    theme_js = (REPO_ROOT / "static" / "js" / "theme.js").read_text(encoding="utf-8")

    # (a) Blocked localStorage (SecurityError) resilience
    blocked_result = _run_playwright(
        f"""
    await page.emulateMedia({{ colorScheme: 'dark' }});
    await page.addInitScript(() => {{
      Object.defineProperty(window, 'localStorage', {{
        configurable: true,
        get() {{
          throw new DOMException('Storage blocked', 'SecurityError');
        }},
      }});
    }});
    await page.setContent('<!doctype html><html><head></head><body></body></html>');
    await page.addScriptTag({{ content: {json.dumps(theme_js)} }});
    return await page.evaluate(() => ({{
      theme: document.documentElement.dataset.theme,
      density: document.documentElement.dataset.density,
    }}));
"""
    )
    assert blocked_result["theme"] == "dark"
    assert blocked_result["density"] == "comfortable"

    # (b) Compact density & (c) Print media on a real origin with localStorage enabled
    html = """<!doctype html>
<html>
  <head></head>
  <body>
    <header class="topbar">Topbar</header>
    <input type="text" class="ui-input" id="inp" value="Control">
    <button type="button" class="ui-button" id="btn">Action</button>
  </body>
</html>"""

    result = _run_playwright(
        f"""
    await page.emulateMedia({{ colorScheme: 'dark' }});
    await page.route('http://govtic.test/', async route => {{
      await route.fulfill({{ status: 200, contentType: 'text/html', body: {json.dumps(html)} }});
    }});
    await page.goto('http://govtic.test/');
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    await page.addScriptTag({{ content: {json.dumps(theme_js)} }});

    const initial = await page.evaluate(() => {{
      const root = document.documentElement;
      const inp = document.getElementById('inp');
      return {{
        theme: root.dataset.theme,
        density: root.dataset.density,
        controlHeightDefault: getComputedStyle(root).getPropertyValue('--gov-control-height').trim(),
        inputMinHeightDefault: getComputedStyle(inp).minHeight,
      }};
    }});

    await page.evaluate(() => window.govticTheme.setDensity('compact'));
    const compact = await page.evaluate(() => {{
      const root = document.documentElement;
      const inp = document.getElementById('inp');
      return {{
        density: root.dataset.density,
        controlHeightCompact: getComputedStyle(root).getPropertyValue('--gov-control-height').trim(),
        inputMinHeightCompact: getComputedStyle(inp).minHeight,
      }};
    }});

    await page.evaluate(() => window.govticTheme.setTheme('dark'));
    await page.emulateMedia({{ media: 'print' }});
    const printMedia = await page.evaluate(() => {{
      const root = document.documentElement;
      const topbar = document.querySelector('.topbar');
      const btn = document.getElementById('btn');
      return {{
        theme: root.dataset.theme,
        govBg: getComputedStyle(root).getPropertyValue('--gov-bg').trim().toLowerCase(),
        govSurface: getComputedStyle(root).getPropertyValue('--gov-surface').trim().toLowerCase(),
        topbarDisplay: getComputedStyle(topbar).display,
        btnDisplay: getComputedStyle(btn).display,
      }};
    }});

    return {{ initial, compact, printMedia }};
"""
    )
    assert result["initial"]["theme"] == "dark"
    assert result["initial"]["density"] == "comfortable"
    assert result["initial"]["inputMinHeightDefault"] == "40px"

    assert result["compact"]["density"] == "compact"
    assert result["compact"]["controlHeightCompact"] == "2.25rem"
    assert result["compact"]["inputMinHeightCompact"] == "36px"

    assert result["printMedia"]["theme"] == "dark"
    assert result["printMedia"]["govBg"] in {"#fff", "#ffffff"}
    assert result["printMedia"]["govSurface"] in {"#fff", "#ffffff"}
    assert result["printMedia"]["topbarDisplay"] == "none"
    assert result["printMedia"]["btnDisplay"] == "none"


@pytest.mark.browser
def test_t2_15_02_reduced_motion_preserves_spinners_and_disables_dialog_toast_animations():
    """prefers-reduced-motion: reduce suppresses dialog/toast animations while keeping spinners spinning."""
    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")

    result = _run_playwright(
        f"""
    await page.emulateMedia({{ reducedMotion: 'reduce' }});
    await page.setContent(`
      <dialog class="ui-dialog" id="dlg" open>Dialog</dialog>
      <div class="ui-toast" id="toast">Toast</div>
      <span class="ui-spinner" id="spinner"></span>
      <button type="button" class="ui-button is-loading" id="loading-btn">
        <span data-action-label>Saving</span>
      </button>
    `);
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    return await page.evaluate(() => {{
      const dlg = getComputedStyle(document.getElementById('dlg'));
      const toast = getComputedStyle(document.getElementById('toast'));
      const spinner = getComputedStyle(document.getElementById('spinner'));
      const btnAfter = getComputedStyle(document.getElementById('loading-btn'), '::after');
      return {{
        dlgAnimationName: dlg.animationName,
        toastAnimationName: toast.animationName,
        spinnerAnimationName: spinner.animationName,
        spinnerAnimationDuration: spinner.animationDuration,
        spinnerIterationCount: spinner.animationIterationCount,
        btnAfterAnimationName: btnAfter.animationName,
        btnAfterAnimationDuration: btnAfter.animationDuration,
        btnAfterIterationCount: btnAfter.animationIterationCount,
      }};
    }});
"""
    )
    assert result["dlgAnimationName"] == "none"
    assert result["toastAnimationName"] == "none"
    assert result["spinnerAnimationName"] == "gov-spin"
    assert result["spinnerAnimationDuration"] == "1.6s"
    assert result["spinnerIterationCount"] == "infinite"
    assert result["btnAfterAnimationName"] == "gov-spin"
    assert result["btnAfterAnimationDuration"] == "1.6s"
    assert result["btnAfterIterationCount"] == "infinite"


def test_t2_15_03_process_diagram_generator_negative_and_cyclic_boundaries():
    """Diagram CLI rejects unknown keys; graphToBpmn rejects invalid graphs and handles finite cycles."""
    _require_node()
    if (REPO_ROOT / "node_modules" / "esbuild").exists() and (
        REPO_ROOT / "node_modules" / "@playwright" / "test"
    ).exists():
        bad_cli = subprocess.run(
            ["node", "frontend/build-process-diagrams.mjs", "--check", "--key=__nonexistent__"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert bad_cli.returncode != 0
        assert "Unknown diagram key" in bad_cli.stderr

    cli_source = (REPO_ROOT / "frontend" / "build-process-diagrams.mjs").read_text(encoding="utf-8")
    match = re.search(r"from\s+['\"]([^'\"]*process-diagram-builder[^'\"]*)['\"]", cli_source)
    assert match is not None, (
        "Could not resolve process-diagram-builder import from build-process-diagrams.mjs"
    )
    builder_path = (REPO_ROOT / "frontend" / match.group(1)).resolve()
    assert builder_path.is_file(), f"Resolved builder path does not exist: {builder_path}"

    node_script = f"""
const mod = await import({json.dumps(builder_path.as_uri())});
const {{ graphToBpmn }} = mod;

const expectThrow = (label, fn) => {{
  let threw = false;
  try {{ fn(); }} catch (err) {{ threw = err instanceof Error && err.message.length > 0; }}
  if (!threw) throw new Error(`Expected graphToBpmn to throw for: ${{label}}`);
}};

expectThrow('empty nodes', () => graphToBpmn({{ key: 'empty', name: 'Empty', nodes: [], flows: [] }}));
expectThrow('duplicate ids', () => graphToBpmn({{
  key: 'dup', name: 'Dup',
  nodes: [
    {{ id: 'n1', type: 'startEvent', name: 'Start', actor: 'Role A' }},
    {{ id: 'n1', type: 'endEvent', name: 'End', actor: 'Role A' }},
  ],
  flows: [],
}}));
expectThrow('dangling flow', () => graphToBpmn({{
  key: 'dangle', name: 'Dangle',
  nodes: [{{ id: 'n1', type: 'startEvent', name: 'Start', actor: 'Role A' }}],
  flows: [{{ source: 'n1', target: 'missing', label: 'bad' }}],
}}));
expectThrow('unsupported type', () => graphToBpmn({{
  key: 'badtype', name: 'BadType',
  nodes: [{{ id: 'n1', type: 'unknownNodeType', name: 'X', actor: 'Role A' }}],
  flows: [],
}}));
expectThrow('invalid timer', () => graphToBpmn({{
  key: 'badtimer', name: 'BadTimer',
  nodes: [{{ id: 'n1', type: 'intermediateCatchEvent', name: 'Wait', actor: 'Role A', timer: {{ invalidKey: 'PT5M' }} }}],
  flows: [],
}}));

const cyclicXml = graphToBpmn({{
  key: 'cycle-test',
  name: 'Cyclic Process',
  description: 'Tests A -> B -> A loop',
  nodes: [
    {{ id: 'start', type: 'startEvent', name: 'Start', actor: 'Analyst' }},
    {{ id: 'step_a', type: 'userTask', name: 'Step A', actor: 'Analyst' }},
    {{ id: 'step_b', type: 'userTask', name: 'Step B', actor: 'Reviewer' }},
    {{ id: 'end', type: 'endEvent', name: 'End', actor: 'Reviewer' }},
  ],
  flows: [
    {{ source: 'start', target: 'step_a', label: '' }},
    {{ source: 'step_a', target: 'step_b', label: 'submit' }},
    {{ source: 'step_b', target: 'step_a', label: 'return' }},
    {{ source: 'step_b', target: 'end', label: 'approve' }},
  ],
}});
console.log(JSON.stringify({{
  hasDefinitions: cyclicXml.includes('<bpmn:definitions'),
  hasProcess: cyclicXml.includes('id="Process_cycle-test"'),
  hasBothTasks: cyclicXml.includes('Step A') && cyclicXml.includes('Step B'),
  flowCount: (cyclicXml.match(/<bpmn:sequenceFlow /g) || []).length,
}}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node builder check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary == {
        "hasDefinitions": True,
        "hasProcess": True,
        "hasBothTasks": True,
        "flowCount": 4,
    }


@pytest.mark.browser
def test_t2_15_04_action_alignment_and_indicator_scope_missing_dom_cascade_and_non_overwrite():
    """action-alignment.js and indicator-scope.js guard missing DOM, cascade-clear dependents, and preserve pre-populated #id_unit."""
    alignment_js = (REPO_ROOT / "static" / "js" / "action-alignment.js").read_text(encoding="utf-8")
    indicator_js = (REPO_ROOT / "static" / "js" / "indicator-scope.js").read_text(encoding="utf-8")

    # (a) Empty document guard — 0 uncaught page errors
    _run_playwright(
        f"""
    await page.setContent('<div>Empty DOM</div>');
    await page.addScriptTag({{ content: {json.dumps(alignment_js)} }});
    await page.addScriptTag({{ content: {json.dumps(indicator_js)} }});
    return {{ ok: true }};
"""
    )

    # (b) & (c) Cascade clearing and #id_unit non-overwrite
    membership = json.dumps({"sol1": {"goal": ["G1"], "needs": ["N1"], "contributing_goals": ["CG1"]}})
    result = _run_playwright(
        f"""
    await page.setContent(`
      <form id="align-form">
        <select id="id_alignment_level" data-cleared="Cleared dependent fields">
          <option value="S" selected>Strategic</option>
          <option value="T">Tactical</option>
        </select>
        <select id="id_alignment_objective">
          <option value="">--</option>
          <option value="S:1" selected>Strat Obj</option>
          <option value="T:1">Tact Obj</option>
        </select>
        <select id="id_goal">
          <option value="">--</option>
          <option value="G1" data-objective="S:1" selected>Goal 1</option>
          <option value="G2" data-objective="S:1">Goal 2 (out of sol1)</option>
        </select>
        <select id="id_solution" data-solution-choices='{membership}' data-cleared="Removed: %(items)s">
          <option value="">--</option>
          <option value="sol1">Solution 1</option>
        </select>
        <select id="id_needs" multiple>
          <option value="N1" selected>Need 1</option>
          <option value="N2" selected>Need 2 (out of sol1)</option>
        </select>
        <select id="id_contributing_goals" multiple>
          <option value="CG1" selected>CG 1</option>
          <option value="CG2" selected>CG 2 (out of sol1)</option>
        </select>
      </form>
      <form id="ind-form">
        <select id="id_target_kind" data-level-message="Institutional only in strategic" data-unit-message="Suggested: %(unit)s">
          <option value="">--</option>
          <option value="institutional_objective" selected>Institutional</option>
          <option value="service">Service</option>
        </select>
        <select id="id_management_level">
          <option value="STRATEGIC" selected>Strategic</option>
          <option value="TACTICAL">Tactical</option>
        </select>
        <select name="service" id="id_service">
          <option value="">--</option>
          <option value="svc1" data-unit-id="u2">Service 1</option>
        </select>
        <select id="id_unit">
          <option value="">--</option>
          <option value="u1" selected>Unit 1 (pre-existing)</option>
          <option value="u2">Unit 2</option>
        </select>
      </form>
    `);
    await page.addScriptTag({{ content: {json.dumps(alignment_js)} }});
    await page.addScriptTag({{ content: {json.dumps(indicator_js)} }});

    return await page.evaluate(() => {{
      const solution = document.getElementById('id_solution');
      solution.value = 'sol1';
      solution.dispatchEvent(new Event('change'));
      const afterSolution = {{
        needsSelected: [...document.getElementById('id_needs').selectedOptions].map(o => o.value),
        cgSelected: [...document.getElementById('id_contributing_goals').selectedOptions].map(o => o.value),
        solNote: solution.nextElementSibling.textContent,
      }};

      const level = document.getElementById('id_alignment_level');
      level.value = 'T';
      level.dispatchEvent(new Event('change'));
      const afterLevel = {{
        objValue: document.getElementById('id_alignment_objective').value,
        goalValue: document.getElementById('id_goal').value,
        levelNote: document.getElementById('alignment-level-note').textContent,
      }};

      const alignObj = document.getElementById('id_alignment_objective');
      alignObj.value = 'T:1';
      alignObj.dispatchEvent(new Event('change'));
      const levelNoteAfterObjectiveChange = document.getElementById('alignment-level-note').textContent;

      const indLevel = document.getElementById('id_management_level');
      indLevel.value = 'TACTICAL';
      indLevel.dispatchEvent(new Event('change', {{ bubbles: true }}));
      const instOption = document.querySelector('#id_target_kind option[value="institutional_objective"]');
      const afterIndLevel = {{
        instDisabled: instOption.disabled,
        targetValue: document.getElementById('id_target_kind').value,
        levelNote: indLevel.nextElementSibling.textContent,
      }};

      const target = document.getElementById('id_target_kind');
      const svc = document.getElementById('id_service');
      const unit = document.getElementById('id_unit');
      target.value = 'service';
      svc.value = 'svc1';
      svc.dispatchEvent(new Event('change', {{ bubbles: true }}));
      const prePopulatedUnit = unit.value;
      const afterSvcSelect = {{
        svcRequired: svc.required,
        unitRequired: unit.required,
        indNote: document.getElementById('indicator-scope-note').textContent,
      }};

      unit.value = '';
      svc.dispatchEvent(new Event('change', {{ bubbles: true }}));
      const autoFilledEmptyUnit = unit.value;

      return {{
        afterSolution,
        afterLevel,
        levelNoteAfterObjectiveChange,
        afterIndLevel,
        afterSvcSelect,
        prePopulatedUnit,
        autoFilledEmptyUnit,
      }};
    }});
"""
    )
    assert result["afterSolution"]["needsSelected"] == ["N1"]
    assert result["afterSolution"]["cgSelected"] == ["CG1"]
    assert "Need 2" in result["afterSolution"]["solNote"]

    assert result["afterLevel"]["objValue"] == ""
    assert result["afterLevel"]["goalValue"] == ""
    assert result["afterLevel"]["levelNote"] == "Cleared dependent fields"
    assert result["levelNoteAfterObjectiveChange"] == ""

    assert result["afterIndLevel"]["instDisabled"] is True
    assert result["afterIndLevel"]["targetValue"] == ""
    assert result["afterIndLevel"]["levelNote"] == "Institutional only in strategic"
    assert result["afterSvcSelect"] == {
        "svcRequired": True,
        "unitRequired": True,
        "indNote": "Suggested: Unit 2",
    }
    assert result["prePopulatedUnit"] == "u1"
    assert result["autoFilledEmptyUnit"] == "u2"


@pytest.mark.browser
def test_t2_15_05_session_lifetime_network_abort_503_malformed_json_401_account_mismatch():
    """session-lifetime.js handles network aborts, 503 HTML, bad JSON, 401 submit blocking, account mismatch, and aria-busy."""
    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    session_js = (REPO_ROOT / "static" / "js" / "session-lifetime.js").read_text(encoding="utf-8")

    html_shell = """<!doctype html>
<html><head></head><body>
  <form id="work-form" action="/save/" method="post">
    <input type="hidden" name="csrfmiddlewaretoken" value="csrf-1">
    <input id="draft-input" name="title" value="Important unsaved edit">
    <button id="save-btn" type="submit">Save</button>
  </form>
  <script id="session-lifetime" type="application/json">
    {"url": "/account/session/", "user": "alice", "idle": 900, "absolute": 28800, "warning": 120}
  </script>
  <dialog class="ui-dialog session-dialog" id="session-dialog">
    <div class="ui-dialog-body">
      <p id="session-description">
        <span data-session-warning>Warning</span>
        <span data-session-absolute hidden>Absolute</span>
        <span data-session-expired hidden>Expired</span>
      </p>
      <div role="status">
        <p data-session-checking hidden>Checking</p>
        <p data-session-signed-out hidden>Signed out</p>
        <p data-session-confirmed hidden>Confirmed</p>
        <p data-session-error hidden>Error</p>
      </div>
      <p data-session-account role="alert" hidden>Account mismatch</p>
    </div>
    <div class="ui-dialog-footer">
      <button type="button" data-session-dismiss>Dismiss</button>
      <button type="button" data-session-check hidden>
        <span data-session-check-ready>Check</span>
        <span data-session-check-pending hidden>Pending</span>
      </button>
      <a href="/account/login/" data-session-login hidden>Login</a>
      <button type="button" data-session-continue>Continue</button>
    </div>
  </dialog>
</body></html>"""

    result = _run_playwright(
        f"""
    let mode = 'ok';
    let sessionHits = 0;
    let saveHits = 0;
    await page.route('http://govtic.test/form/', async route => {{
      await route.fulfill({{ status: 200, contentType: 'text/html', body: {json.dumps(html_shell)} }});
    }});
    await page.route('http://govtic.test/save/', async route => {{
      saveHits += 1;
      await route.fulfill({{ status: 200, contentType: 'text/html', body: 'SAVED_NAVIGATED' }});
    }});
    await page.route('http://govtic.test/account/session/', async route => {{
      sessionHits += 1;
      if (mode === 'first_submit_timeout' && route.request().method() === 'GET') {{
        mode = 'ok';
        return; // Leave this status request unanswered until the browser's deadline.
      }}
      if (mode === 'abort') return route.abort('failed');
      if (mode === '503') return route.fulfill({{ status: 503, contentType: 'text/html', body: '<h1>503</h1>' }});
      if (mode === 'badjson') return route.fulfill({{ status: 200, contentType: 'application/json', body: '{{bad' }});
      if (mode === '401') return route.fulfill({{ status: 401, contentType: 'application/json', body: '{{}}' }});
      if (mode === 'mismatch') return route.fulfill({{
        status: 200, contentType: 'application/json',
        body: JSON.stringify({{ user: 'bob', idle: 900, absolute: 28800, csrf: 'csrf-2' }}),
      }});
      if (mode === 'slow_ok') {{
        await new Promise(r => setTimeout(r, 150));
      }}
      return route.fulfill({{
        status: 200, contentType: 'application/json',
        body: JSON.stringify({{ user: 'alice', idle: 900, absolute: 28800, csrf: 'csrf-2' }}),
      }});
    }});

    await page.goto('http://govtic.test/form/');
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    const initResp = page.waitForResponse(r => r.url().endsWith('/account/session/'));
    await page.addScriptTag({{ content: {json.dumps(session_js)} }});
    await initResp;
    await page.evaluate(() => new Promise(r => setTimeout(r, 0)));

    const state = () => page.evaluate(() => ({{
      url: location.href,
      open: document.getElementById('session-dialog').open,
      errorHidden: document.querySelector('[data-session-error]').hidden,
      signedOutHidden: document.querySelector('[data-session-signed-out]').hidden,
      accountHidden: document.querySelector('[data-session-account]').hidden,
      draftValue: document.getElementById('draft-input').value,
      checkBusy: document.querySelector('[data-session-check]').getAttribute('aria-busy'),
      checkDisabled: document.querySelector('[data-session-check]').disabled,
    }}));

    const resetToOk = async () => {{
      mode = 'ok';
      const prevHits = sessionHits;
      const resp = page.waitForResponse(r => r.url().endsWith('/account/session/') && r.status() === 200);
      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      await resp;
      await page.waitForFunction(
        () => !document.getElementById('session-dialog').open &&
              document.querySelector('[data-session-error]').hidden &&
              document.querySelector('[data-session-signed-out]').hidden &&
              document.querySelector('[data-session-account]').hidden,
        null,
        {{ timeout: 5000 }},
      );
      await page.evaluate(() => new Promise(r => setTimeout(r, 0)));
      return sessionHits > prevHits;
    }};

    mode = 'abort';
    const abortFail = page.waitForEvent('requestfailed', req => req.url().endsWith('/account/session/'));
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await abortFail;
    await page.waitForFunction(
      () => document.getElementById('session-dialog').open && !document.querySelector('[data-session-error]').hidden,
      null,
      {{ timeout: 5000 }},
    );
    const onAbort = await state();

    const resetAfterAbort = await resetToOk();
    mode = '503';
    const resp503 = page.waitForResponse(r => r.url().endsWith('/account/session/') && r.status() === 503);
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await resp503;
    await page.waitForFunction(
      () => document.getElementById('session-dialog').open && !document.querySelector('[data-session-error]').hidden,
      null,
      {{ timeout: 5000 }},
    );
    const on503 = await state();

    const resetAfter503 = await resetToOk();
    mode = 'badjson';
    const respBadJson = page.waitForResponse(r => r.url().endsWith('/account/session/') && r.status() === 200);
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await respBadJson;
    await page.waitForFunction(
      () => document.getElementById('session-dialog').open && !document.querySelector('[data-session-error]').hidden,
      null,
      {{ timeout: 5000 }},
    );
    const onBadJson = await state();

    const resetAfterBadJson = await resetToOk();
    mode = '401';
    const resp401 = page.waitForResponse(r => r.url().endsWith('/account/session/') && r.status() === 401);
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await resp401;
    await page.waitForFunction(
      () => !document.querySelector('[data-session-signed-out]').hidden,
      null,
      {{ timeout: 5000 }},
    );
    await page.evaluate(() => {{
      document.getElementById('work-form').requestSubmit();
      return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    }});
    const on401Submit = await state();

    // Verify aria-busy during pending [data-session-check] click
    mode = 'slow_ok';
    const checkClick = page.evaluate(() => document.querySelector('[data-session-check]').click());
    await page.waitForFunction(
      () => document.querySelector('[data-session-check]').getAttribute('aria-busy') === 'true',
      null,
      {{ timeout: 5000 }},
    );
    const whileBusy = await state();
    await checkClick;
    await page.waitForFunction(
      () => document.querySelector('[data-session-check]').getAttribute('aria-busy') === null,
      null,
      {{ timeout: 5000 }},
    );
    const afterBusy = await state();

    mode = 'mismatch';
    const respMismatch = page.waitForResponse(r => r.url().endsWith('/account/session/') && r.status() === 200);
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await respMismatch;
    await page.waitForFunction(
      () => !document.querySelector('[data-session-account]').hidden,
      null,
      {{ timeout: 5000 }},
    );
    const onMismatch = await state();

    const rejectedSaves = saveHits;
    const checksBeforeRecovery = sessionHits;
    await resetToOk();
    // Submit twice while a passive check is in flight. Only the fresh,
    // authenticated check may release the original form.
    let markHeartbeatStarted;
    const heartbeatStarted = new Promise(resolve => {{
      markHeartbeatStarted = resolve;
    }});
    await page.route('http://govtic.test/account/session/', route => {{
      markHeartbeatStarted(route);
    }}, {{ times: 1 }});
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    const heartbeat = await heartbeatStarted;
    await page.evaluate(() => {{
      const form = document.getElementById('work-form');
      form.requestSubmit();
      form.requestSubmit();
    }});
    const confirmed = page.waitForResponse(response =>
      response.url().endsWith('/account/session/') && response.request().method() === 'GET');
    mode = 'first_submit_timeout';
    await heartbeat.abort('failed');
    await confirmed;
    await page.waitForURL('http://govtic.test/save/');

    return {{
      resets: [resetAfterAbort, resetAfter503, resetAfterBadJson],
      saveHits,
      rejectedSaves,
      checksBeforeRecovery,
      onAbort,
      on503,
      onBadJson,
      on401Submit,
      whileBusy,
      afterBusy,
      onMismatch,
    }};
"""
    )
    assert result["resets"] == [True, True, True]
    assert result["rejectedSaves"] == 0
    assert result["checksBeforeRecovery"] == 10
    assert result["saveHits"] == 1
    for key in ("onAbort", "on503", "onBadJson"):
        assert result[key]["open"] is True
        assert result[key]["errorHidden"] is False
        assert result[key]["draftValue"] == "Important unsaved edit"

    assert result["on401Submit"]["signedOutHidden"] is False
    assert result["on401Submit"]["url"] == "http://govtic.test/form/"
    assert result["on401Submit"]["draftValue"] == "Important unsaved edit"

    assert result["whileBusy"]["checkBusy"] == "true"
    assert result["whileBusy"]["checkDisabled"] is True
    assert result["afterBusy"]["checkBusy"] is None
    assert result["afterBusy"]["checkDisabled"] is False

    assert result["onMismatch"]["accountHidden"] is False
    assert result["onMismatch"]["open"] is True


@pytest.mark.browser
def test_t2_15_06_searchable_select_disabled_follows_and_htmx_lifecycle():
    """searchable-select.js skips disabled selects, filters data-follows preserving initial selection, and handles HTMX lifecycle."""
    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    searchable_js = (REPO_ROOT / "static" / "js" / "searchable-select.js").read_text(encoding="utf-8")

    result = _run_playwright(
        f"""
    await page.setContent(`
      <select id="disabled_sel" data-searchable disabled>
        <option value="1" selected>Disabled Opt</option>
      </select>
      <form id="scope-form">
        <select id="id_unit" name="unit">
          <option value="u1" selected>Unit 1</option>
          <option value="u2">Unit 2</option>
        </select>
        <select id="id_owner" name="owner" data-searchable data-follows="unit" data-dependent-selection>
          <option value="">--</option>
          <option value="p1" data-units="u1">Person U1</option>
          <option value="p2" data-units="u2" selected>Person U2</option>
        </select>
      </form>
    `);
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    await page.addScriptTag({{ content: {json.dumps(searchable_js)} }});

    return await page.evaluate(() => {{
      const disabledSel = document.getElementById('disabled_sel');
      const owner = document.getElementById('id_owner');
      const unit = document.getElementById('id_unit');
      const form = document.getElementById('scope-form');
      const statusEl = form.querySelector('.select-dependency-status[role="status"]');

      const disabledEnhanced = Boolean(disabledSel.tomselect);
      const initialKeptValue = owner.tomselect.getValue();

      // Trigger leader change to u1: out-of-unit p2 must now be removed/cleared
      unit.value = 'u1';
      unit.dispatchEvent(new Event('change'));
      const afterLeaderChangeValue = owner.tomselect.getValue();
      const optionKeysAfterChange = Object.keys(owner.tomselect.options);

      // HTMX load idempotency
      document.dispatchEvent(new CustomEvent('htmx:load', {{ detail: {{ elt: form }} }}));
      const pickerCountAfterReload = document.querySelectorAll('#id_owner_picker').length;

      // HTMX afterSwap: previously selected p1 becomes ineligible -> warning status & cleared value
      owner.tomselect.setValue('p1');
      owner.innerHTML = '<option value="">--</option><option value="p3" data-units="u1">Person U1 New</option><option value="p4" data-units="u2">Person U2 New</option>';
      owner.dispatchEvent(new CustomEvent('htmx:afterSwap'));
      const afterSwapIneligible = {{
        value: owner.tomselect.getValue(),
        options: Object.keys(owner.tomselect.options),
        statusRole: statusEl ? statusEl.getAttribute('role') : null,
        statusText: statusEl ? statusEl.textContent : null,
      }};

      // HTMX afterSwap: server-rendered selected p3 is preserved & warning status cleared
      owner.innerHTML = '<option value="">--</option><option value="p3" data-units="u1" selected>Person U1 New</option><option value="p4" data-units="u2">Person U2 New</option>';
      owner.dispatchEvent(new CustomEvent('htmx:afterSwap'));
      const afterSwapSelected = {{
        value: owner.tomselect.getValue(),
        options: Object.keys(owner.tomselect.options),
        statusText: statusEl ? statusEl.textContent : null,
      }};

      // HTMX beforeCleanupElement destroys tomselect instance
      document.dispatchEvent(new CustomEvent('htmx:beforeCleanupElement', {{ detail: {{ elt: form }} }}));
      const destroyedAfterCleanup = !owner.tomselect;

      return {{
        disabledEnhanced,
        initialKeptValue,
        afterLeaderChangeValue,
        optionKeysAfterChange,
        pickerCountAfterReload,
        afterSwapIneligible,
        afterSwapSelected,
        destroyedAfterCleanup,
      }};
    }});
"""
    )
    assert result["disabledEnhanced"] is False
    assert result["initialKeptValue"] == "p2"
    assert result["afterLeaderChangeValue"] == ""
    assert "p1" in result["optionKeysAfterChange"]
    assert "p2" not in result["optionKeysAfterChange"]
    assert result["pickerCountAfterReload"] == 1
    assert result["afterSwapIneligible"]["value"] == ""
    assert "p3" in result["afterSwapIneligible"]["options"]
    assert "p1" not in result["afterSwapIneligible"]["options"]
    assert "p4" not in result["afterSwapIneligible"]["options"]
    assert result["afterSwapIneligible"]["statusRole"] == "status"
    assert (
        result["afterSwapIneligible"]["statusText"]
        == "The previous selection is no longer eligible. Choose a person from the updated list."
    )
    assert result["afterSwapSelected"]["value"] == "p3"
    assert "p4" not in result["afterSwapSelected"]["options"]
    assert result["afterSwapSelected"]["statusText"] == ""
    assert result["destroyedAfterCleanup"] is True


# ---------------------------------------------------------------------------
# Feature #16 — Templates, Template Tags & UI Components (Tier 2)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_t2_16_01_no_undefined_legacy_bootstrap_classes_in_templates_or_rendered_pages(
    client, user_factory, unit
):
    """Templates and rendered management pages must not emit undefined legacy/Bootstrap UI classes."""
    # Note: .small (4 template lines) and dead legacy modifiers (img-fluid, ui-button-link, ui-list-flush)
    # are tracked for M5 minor polish per PROJECT.md rather than M4's Bug #23 contract.
    forbidden_classes = {
        "spinner-border",
        "ui-help",
        "form-text",
        "text-warning-emphasis",
    }
    django_tag_re = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.DOTALL)
    class_attr_re = re.compile(r'\bclass\s*=\s*"([^"]*)"|\bclass\s*=\s*\'([^\']*)\'')

    def find_forbidden(text: str) -> list[str]:
        cleaned = django_tag_re.sub(lambda m: "\n" * m.group(0).count("\n") + " ", text)
        found: list[str] = []
        for match in class_attr_re.finditer(cleaned):
            raw = match.group(1) if match.group(1) is not None else match.group(2)
            tokens = set(re.split(r"\s+", raw.strip())) - {""}
            hits = sorted(tokens & forbidden_classes)
            if hits:
                line = cleaned.count("\n", 0, match.start()) + 1
                found.append(f"L{line}: {hits}")
        return found

    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    for canonical in (
        "ui-tone-neutral",
        "ui-tone-secondary",
        "ui-spinner",
        "ui-hint",
        "text-warning",
    ):
        assert re.search(rf"\.{re.escape(canonical)}(?![a-zA-Z0-9_-])", igov_css), (
            f"Expected canonical class .{canonical} in igovmanager.css"
        )

    template_offenders: list[str] = []
    for root in TEMPLATE_ROOTS:
        for path in sorted(root.rglob("*.html")):
            hits = find_forbidden(path.read_text(encoding="utf-8"))
            if hits:
                template_offenders.append(f"{path.relative_to(REPO_ROOT)} -> {hits}")

    # Also render the affected detail pages live to verify runtime HTML parity
    contract_mgr = user_factory(role=Role.CONTRACT_MANAGER, unit=None, username="e4_t2_contract_mgr")
    client.force_login(contract_mgr)
    exp = ExportRequest.objects.create(
        requested_by=contract_mgr, format=ExportFormat.CSV, status=ExportStatus.PROCESSING
    )
    imp = ImportBatch.objects.create(
        original_name="imp.csv",
        status=ImportStatus.PROCESSING,
        source_hash="e4-t2-hash",
        uploaded_by=contract_mgr,
    )
    rendered_pages = {
        "export_detail": client.get(reverse("management:export-detail", args=[exp.pk])),
        "import_detail": client.get(reverse("management:import-detail", args=[imp.pk])),
    }

    arch = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username="e4_t2_arch")
    client.force_login(arch)
    TopologyNode.objects.create(kind=NodeKind.BUSINESS_SERVICE, label="T2 Node", unit=unit)
    rendered_pages["topology"] = client.get(reverse("management:topology"))

    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="e4_t2_pm")
    client.force_login(pm)
    today = date(2026, 6, 1)
    proj = Project.objects.create(
        code="E4-T2-SCRUM",
        title="T2 Scrum",
        description="desc",
        unit=unit,
        manager=pm,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        approach=ProjectApproach.SCRUM,
        scrum_enabled=True,
        planned_start=today,
        planned_end=today + timedelta(days=60),
        status=ProjectStatus.PLANNED,
        created_by=pm,
    )
    Sprint.objects.create(
        project=proj,
        title="S1",
        start_date=today,
        end_date=today + timedelta(days=10),
        state=SprintState.ACTIVE,
    )
    s2 = Sprint.objects.create(
        project=proj,
        title="S2",
        start_date=today + timedelta(days=11),
        end_date=today + timedelta(days=20),
        state=SprintState.PLANNED,
    )
    rendered_pages["project_scrum_detail"] = client.get(
        reverse("management:project-scrum-detail", args=[proj.pk, "sprints", s2.pk])
    )
    pool_task = Task.objects.create(
        title="T2 Pool Task",
        unit=unit,
        structure_type=TaskStructure.ACTIVITY,
        status=TaskStatus.TODO,
        required_role=AccessRole.objects.get(pk=Role.PROJECT_MANAGER),
    )
    rendered_pages["task_detail"] = client.get(reverse("management:task-detail", args=[pool_task.pk]))

    gov = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="e4_t2_gov")
    client.force_login(gov)
    risk_cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY).first()
    risk = GovernanceRisk.objects.create(
        code="E4-T2-RSK",
        title="T2 Risk",
        description="desc",
        category=risk_cat,
        unit=unit,
        owner=gov,
        probability=2,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="plan",
        next_review=today + timedelta(days=30),
    )
    RiskFactor.objects.create(
        risk=risk, role=RiskFactorRole.CAUSE, source=RiskFactorSource.INTERNAL, description="Cause factor"
    )
    rendered_pages["risk_detail"] = client.get(reverse("management:risk-detail", args=[risk.pk]))

    rendered_offenders: list[str] = []
    for name, resp in rendered_pages.items():
        assert resp.status_code == 200, f"{name} returned {resp.status_code}"
        hits = find_forbidden(resp.content.decode("utf-8"))
        if hits:
            rendered_offenders.append(f"{name} -> {hits}")

    assert template_offenders == [] and rendered_offenders == [], (
        f"Undefined legacy UI classes detected: templates={template_offenders}, rendered={rendered_offenders}"
    )


def test_t2_16_02_xss_escaping_and_zero_safe_autoescape_off():
    """Custom tags/filters HTML-escape XSS payloads and templates contain zero |safe or {% autoescape off %}."""
    safe_hits: list[str] = []
    for root in TEMPLATE_ROOTS:
        for path in sorted(root.rglob("*.html")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"\|\s*safe\b|\{%\s*autoescape\s+off\b", text):
                safe_hits.append(str(path.relative_to(REPO_ROOT)))
    assert safe_hits == [], f"Raw HTML sinks found in templates: {safe_hits}"

    payload = '<script>alert(1)</script>" onmouseover="x'
    archived_finding = ComplianceFinding(program=ComplianceProgram(status="ARCHIVED"))
    tpl = Template(
        "{% load igovmanager compliance_lifecycle %}"
        '<div id="rc">{{ payload|record_code }}</div>'
        '<div id="bs">{{ slash_payload|break_after_slash }}</div>'
        '<pre id="pj">{{ json_payload|pretty_json }}</pre>'
        '<div id="tm">{% term "unknown_xss_key" payload %}</div>'
        '<table><tr>{% sort_header "name" payload %}</tr></table>'
        '<div id="sl">{% scope_link %}{{ payload }}{% endscope_link %}</div>'
        '<div id="as">{{ finding|archive_status:payload }}</div>'
    )
    rendered = tpl.render(
        Context(
            {
                "payload": payload,
                "slash_payload": f"A/{payload}/B",
                "json_payload": {"xss": payload},
                "finding": archived_finding,
            }
        )
    )
    assert "<script" not in rendered
    assert 'onmouseover="x' not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


def test_t2_16_03_error_500_renders_without_request_context_or_database(monkeypatch):
    """500.html renders safely with plain dict context even if GovernanceSettings raises DatabaseError."""
    calls: list[tuple[tuple, dict]] = []

    def raise_db_error(*args, **kwargs):
        calls.append((args, kwargs))
        raise DatabaseError("simulated db outage")

    monkeypatch.setattr(GovernanceSettings.objects, "get_or_create", raise_db_error)

    html = loader.get_template("500.html").render({"request_id": "req-500-boundary"})
    assert len(calls) == 1
    assert "req-500-boundary" in html
    assert "Error 500" in html
    assert reverse("public:home") in html
    assert reverse("management:index") in html


@pytest.mark.django_db
def test_t2_16_04_error_403_404_and_module_disabled_authenticated_vs_anonymous(client, user_factory, unit):
    """Error handlers switch between public base.html and authenticated management/base.html / module_disabled.html."""
    anon_pub_404 = client.get("/nonexistent-e4-public-page/")
    assert anon_pub_404.status_code == 404
    assert 'id="managementSidebar"' not in anon_pub_404.content.decode("utf-8")

    anon_mgmt_404 = client.get("/manage/nonexistent-e4-page/")
    assert anon_mgmt_404.status_code == 404
    assert 'id="managementSidebar"' not in anon_mgmt_404.content.decode("utf-8")

    viewer = user_factory(role=Role.VIEWER, unit=unit, username="e4_t2_viewer")
    client.force_login(viewer)
    auth_mgmt_404 = client.get("/manage/nonexistent-e4-page/")
    assert auth_mgmt_404.status_code == 404
    auth_404_html = auth_mgmt_404.content.decode("utf-8")
    assert 'id="managementSidebar"' in auth_404_html
    assert "Error 404" in auth_404_html

    auth_403 = client.get(reverse("management:import-list"))
    assert auth_403.status_code == 403
    auth_403_html = auth_403.content.decode("utf-8")
    assert 'id="managementSidebar"' in auth_403_html
    assert "Error 403" in auth_403_html

    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="e4_t2_mod_pm")
    client.force_login(pm)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["tasks"]})
    disabled_resp = client.get(reverse("management:task-list"))
    assert disabled_resp.status_code == 403
    disabled_html = disabled_resp.content.decode("utf-8")
    assert 'id="managementSidebar"' in disabled_html
    assert "Module disabled" in disabled_html


def test_t2_16_05_template_tag_missing_context_and_invalid_input_boundaries():
    """Tags degrade cleanly on empty Context({}) without request or DB, while invalid args raise expected exceptions."""
    # Missing-context resilience (note: help_navigation, flow_panel, process_cycles with truthy
    # bpm_deliveries, and record_discussion are request-bound & DB-backed management tags).
    tpl = Template(
        "{% load igovmanager release_links process_cycles %}"
        "{% scope_link %}/manage/tasks/{% endscope_link %}|"
        "{% scope_fields %}|"
        "{% analysis_notice_state as notice %}{{ notice|length }}|"
        "{% export_filter_fields %}|"
        "{% page_url 'page' 2 %}|"
        "{% querystring_without 'page' %}|"
        "{% querystring_without_value 'state' 'OPEN' %}|"
        "{% filter_option_selected 'state' 'OPEN' %}|"
        "{% sort_header 'name' 'Name' %}|"
        "{% nav_attrs 'home' %}|"
        "{% management_nav_attrs 'tasks' %}|"
        "{% management_breadcrumbs %}|"
        "{% audit_history_link None %}|"
        "{% release_relations None %}|"
        "{% process_cycles None %}|"
        "{% portfolio_reference None %}|"
        "{% portfolio_relations None %}|"
        "{% feature_workflows %}|"
        "{% module_link 'management:task-list' %}<a href='/manage/tasks/'>Tasks</a>{% endmodule_link %}"
    )
    rendered = tpl.render(Context({}))
    assert "/manage/tasks/" in rendered
    assert '<th scope="col">Name</th>' in rendered
    assert "<a href='/manage/tasks/'>Tasks</a>" in rendered

    # Invalid syntax / argument boundaries
    with pytest.raises(TemplateSyntaxError):
        Template("{% load module_access %}{% module_link %}{% endmodule_link %}")
    with pytest.raises(TemplateSyntaxError):
        Template(
            '{% load module_access %}{% module_link "management:task-list" invalid_flag %}{% endmodule_link %}'
        )
    with pytest.raises(KeyError):
        action_icon("__nonexistent_icon__")
    with pytest.raises(ValueError):
        localized_date("not-a-valid-iso-date")

    assert record_code("") == ""
    assert record_code(None) == ""
    assert initials("") == ""
    assert initials(None) == ""
    assert status_class("") == "secondary"
    assert status_class(None) == "secondary"
    assert Template("{% load igovmanager %}{{ val|due_hint }}").render(Context({"val": None})) == ""
    assert (
        Template("{% load compliance_lifecycle %}{{ val|followup_summary }}").render(Context({"val": None}))
        == "None"
    )


@pytest.mark.django_db
def test_t2_16_06_svg_sprite_action_icon_completeness_and_preferences_validation(client, user_factory, unit):
    """Every SVG sprite symbol and _action_icon name exists; /account/preferences/ validates auth and choices."""
    sprite_svg = (REPO_ROOT / "static" / "img" / "icons.svg").read_text(encoding="utf-8")
    defined_symbols = set(re.findall(r'<symbol\b[^>]*\bid="([^"]+)"', sprite_svg))
    assert len(defined_symbols) >= 70

    missing_sprites: list[str] = []
    missing_action_icons: list[str] = []
    sprite_re = re.compile(r"(?:icon_sprite\s*\}\}|icons\.svg)#([\w-]+)")
    action_icon_re = re.compile(
        r'\{%\s*include\s+["\']_action_icon\.html["\']\s+with\s+(?:(?!%\})[\s\S])*?\bname=["\']([^"\']+)["\']'
    )
    direct_action_icon_re = re.compile(r'\{%\s*action_icon\s+["\']([^"\']+)["\']\s*%\}')

    for root in TEMPLATE_ROOTS:
        for path in sorted(root.rglob("*.html")):
            text = path.read_text(encoding="utf-8")
            for sym in sprite_re.findall(text):
                if sym not in defined_symbols:
                    missing_sprites.append(f"{path.relative_to(REPO_ROOT)} -> #{sym}")
            for icon_name in (*action_icon_re.findall(text), *direct_action_icon_re.findall(text)):
                if icon_name not in ACTION_ICON_PATHS:
                    missing_action_icons.append(f"{path.relative_to(REPO_ROOT)} -> {icon_name}")

    assert missing_sprites == [], f"Broken SVG sprite references: {missing_sprites}"
    assert missing_action_icons == [], f"Missing ACTION_ICON_PATHS keys: {missing_action_icons}"

    pref_url = reverse("set-display-preferences")
    anon_resp = client.post(pref_url, {"theme": "dark"})
    assert anon_resp.status_code == 302
    assert reverse("login") in anon_resp["Location"]

    user = user_factory(role=Role.VIEWER, unit=unit, username="e4_t2_prefs")
    client.force_login(user)
    with override_settings(LANGUAGE_CODE="en"):
        assert client.post(pref_url, {}).status_code == 400
        assert client.post(pref_url, {"theme": "neon"}).status_code == 400
        assert client.post(pref_url, {"density": "giant"}).status_code == 400
