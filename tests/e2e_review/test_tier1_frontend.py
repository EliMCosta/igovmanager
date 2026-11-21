"""Opaque-box Tier 1 (happy-path) E2E tests for Features #15 and #16."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.template import Context, Template, loader
from django.test import RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from compliance.models import ComplianceFinding, ComplianceProgram
from core.models import AccessRole, ModuleConfiguration, Role
from core.module_access import availability_for_request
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
TAILWIND_BIN = REPO_ROOT / "node_modules" / ".bin" / "tailwindcss"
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


def _run_node(script: str, *, cwd: Path = REPO_ROOT, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    _require_node()
    return subprocess.run(
        ["node", "-e", script],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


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


def _wcag_contrast_ratio(rgb_a: str, rgb_b: str) -> float:
    def parse_rgb(value: str) -> tuple[int, int, int]:
        match = re.fullmatch(
            r"\s*rgba?\(\s*(\d+)\s*[,\s]\s*(\d+)\s*[,\s]\s*(\d+)\s*(?:[,/]\s*([0-9]*\.?[0-9]+%?)\s*)?\)\s*",
            value,
        )
        assert match is not None, f"Could not parse RGB(A) color: {value!r}"
        r, g, b = int(match.group(1)), int(match.group(2)), int(match.group(3))
        assert 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255, f"RGB channel out of range: {value!r}"
        alpha_raw = match.group(4)
        if alpha_raw is not None:
            alpha = float(alpha_raw[:-1]) / 100.0 if alpha_raw.endswith("%") else float(alpha_raw)
            assert alpha > 0.0, f"Color has zero alpha (transparent): {value!r}"
            assert alpha == 1.0, (
                f"Color is semi-transparent (alpha={alpha}); opaque color required: {value!r}"
            )
        return r, g, b

    def rel_lum(rgb: tuple[int, int, int]) -> float:
        channels = []
        for channel in rgb:
            c = channel / 255.0
            channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    l1 = rel_lum(parse_rgb(rgb_a))
    l2 = rel_lum(parse_rgb(rgb_b))
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


# ---------------------------------------------------------------------------
# Feature #15 — Frontend Build, Design Tokens & Client JS (Tier 1)
# ---------------------------------------------------------------------------


def test_t1_15_01_tailwind_css_build_parity(tmp_path: Path):
    """Tailwind CSS CLI compiles frontend/app.css identically to committed static/css/igovmanager.css."""
    if not TAILWIND_BIN.exists():
        pytest.skip("tailwindcss binary not installed in test environment.")
    out_css = tmp_path / "igovmanager.css"
    proc = subprocess.run(
        [
            str(TAILWIND_BIN),
            "-i",
            "frontend/app.css",
            "-o",
            str(out_css),
            "--minify",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"Tailwind build failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert out_css.is_file() and out_css.stat().st_size > 0
    committed_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_bytes()
    assert out_css.read_bytes() == committed_css


def test_t1_15_02_esbuild_bundle_and_vendor_asset_integrity(tmp_path: Path):
    """esbuild bundles bpm-editor.js and searchable-select.js cleanly and matches committed static artifacts."""
    _require_node_module("esbuild")
    bpm_out = (tmp_path / "vendor" / "bpm-editor.js").as_posix()
    sel_out = (tmp_path / "js" / "searchable-select.js").as_posix()
    script = f"""
const esbuild = require('esbuild');
(async () => {{
  const bpm = await esbuild.build({{
    entryPoints: ['frontend/bpm-editor.js'],
    bundle: true,
    minify: true,
    write: false,
    outfile: {json.dumps(bpm_out)},
    loader: {{ '.woff': 'file', '.woff2': 'file', '.ttf': 'file', '.eot': 'file', '.svg': 'file' }},
    legalComments: 'linked',
    target: ['es2022'],
  }});
  const sel = await esbuild.build({{
    entryPoints: ['frontend/searchable-select.js'],
    bundle: true,
    minify: true,
    write: false,
    outfile: {json.dumps(sel_out)},
    legalComments: 'linked',
    target: ['es2022'],
  }});
  const summarize = res => ({{
    errors: res.errors,
    files: res.outputFiles.map(f => ({{
      name: f.path.split('/').pop(),
      size: f.contents.byteLength,
      sha256: require('crypto').createHash('sha256').update(f.contents).digest('hex'),
    }})),
  }});
  console.log(JSON.stringify({{ bpm: summarize(bpm), sel: summarize(sel) }}));
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
    proc = _run_node(script)
    data = json.loads(proc.stdout.strip())
    assert proc.returncode == 0, proc.stderr
    assert data["bpm"]["errors"] == []
    assert data["sel"]["errors"] == []

    import hashlib

    bpm_files = {item["name"]: item for item in data["bpm"]["files"]}
    assert "bpm-editor.js" in bpm_files
    assert "bpm-editor.css" in bpm_files
    assert "bpm-editor.js.LEGAL.txt" in bpm_files
    bpmn_font_files = [name for name in bpm_files if name.startswith("bpmn-")]
    assert len(bpmn_font_files) >= 5

    for name, meta in bpm_files.items():
        committed = REPO_ROOT / "static" / "vendor" / name
        assert committed.is_file(), f"Missing committed vendor artifact: {committed}"
        digest = hashlib.sha256(committed.read_bytes()).hexdigest()
        assert meta["size"] == committed.stat().st_size
        assert meta["sha256"] == digest

    sel_files = {item["name"]: item for item in data["sel"]["files"]}
    assert "searchable-select.js" in sel_files
    committed_sel = REPO_ROOT / "static" / "js" / "searchable-select.js"
    assert committed_sel.is_file()
    assert sel_files["searchable-select.js"]["size"] == committed_sel.stat().st_size
    assert (
        sel_files["searchable-select.js"]["sha256"] == hashlib.sha256(committed_sel.read_bytes()).hexdigest()
    )

    expected_vendor_assets = (
        "htmx.min.js",
        "cytoscape.min.js",
        "frappe-gantt.css",
        "frappe-gantt.umd.js",
        "frappe-gantt-LICENSE.txt",
        "floating-ui.core.min.js",
        "floating-ui.dom.min.js",
        "floating-ui-LICENSE.txt",
        "bpmn-js-LICENSE.txt",
        "tom-select-LICENSE.txt",
        "fonts/inter-normal.woff2",
        "fonts/inter-italic.woff2",
        "fonts/inter-OFL.txt",
        "fonts/ibm-plex-mono-medium.woff2",
        "fonts/ibm-plex-mono-OFL.txt",
    )
    for rel in expected_vendor_assets:
        path = REPO_ROOT / "static" / "vendor" / rel
        assert path.is_file() and path.stat().st_size > 0, f"Missing copied vendor asset: {path}"


@pytest.mark.browser
def test_t1_15_03_design_tokens_defined_and_resolved_in_chromium():
    """All --gov-* tokens referenced in frontend/static CSS resolve in tokens.css and in Chromium."""
    comment_re = re.compile(r"/\*.*?\*/", re.DOTALL)

    def strip_css_comments(raw: str) -> str:
        return comment_re.sub(lambda m: "\n" * m.group(0).count("\n"), raw)

    tokens_css = strip_css_comments((REPO_ROOT / "frontend" / "tokens.css").read_text(encoding="utf-8"))
    defined_tokens = set(re.findall(r"(--gov-[\w-]+)\s*:", tokens_css))
    assert "--gov-ink" in defined_tokens
    assert "--gov-text-md" in defined_tokens
    assert "--gov-font-regular" in defined_tokens

    # Dynamic JS-published tokens have explicit CSS fallbacks when uncomputed at rest.
    js_dynamic_tokens = {"--gov-topbar-height", "--gov-topbar-occlusion"}
    css_sources = list((REPO_ROOT / "frontend").glob("*.css")) + list(
        (REPO_ROOT / "static" / "css").glob("*.css")
    )
    undefined_refs: list[str] = []
    for path in sorted(css_sources):
        text = strip_css_comments(path.read_text(encoding="utf-8"))
        for match in re.finditer(r"var\(\s*(--gov-[\w-]+)", text):
            token = match.group(1)
            if token not in defined_tokens and token not in js_dynamic_tokens:
                line = text.count("\n", 0, match.start()) + 1
                undefined_refs.append(f"{path.relative_to(REPO_ROOT)}:{line} -> {token}")

    assert undefined_refs == [], f"Undefined --gov-* tokens found: {undefined_refs}"

    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    result = _run_playwright(
        f"""
    await page.setContent(`
      <div style="font-size: 24px; font-weight: 700;">
        <div class="help-center">
          <section><details open><summary><h2 id="help-heading">Guide</h2></summary></details></section>
        </div>
        <strong class="form-section-status" id="section-status">Ready</strong>
      </div>
    `);
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    return await page.evaluate(() => {{
      const h2 = document.getElementById('help-heading');
      const status = document.getElementById('section-status');
      return {{
        h2FontSize: getComputedStyle(h2).fontSize,
        statusFontWeight: getComputedStyle(status).fontWeight,
      }};
    }});
"""
    )
    assert result["h2FontSize"] == "16px", f"Expected 16px (--gov-text-md), got {result['h2FontSize']}"
    assert result["statusFontWeight"] == "400", (
        f"Expected 400 (--gov-font-regular), got {result['statusFontWeight']}"
    )


@pytest.mark.browser
def test_t1_15_04_theme_toggle_and_session_dialog_wcag_aa_contrast():
    """theme.js switches light/dark modes and #session-dialog meets WCAG AA contrast (>= 4.5:1) in both."""
    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    session_css = (REPO_ROOT / "static" / "css" / "session-lifetime.css").read_text(encoding="utf-8")
    theme_js = (REPO_ROOT / "static" / "js" / "theme.js").read_text(encoding="utf-8")

    html = """<!doctype html>
<html>
  <head></head>
  <body>
    <dialog class="ui-dialog session-dialog" id="session-dialog">
      <div class="ui-dialog-header"><h2 id="session-title">Session security</h2></div>
      <div class="ui-dialog-body"><p id="session-description">Session warning text</p></div>
    </dialog>
  </body>
</html>"""

    result = _run_playwright(
        f"""
    await page.route('http://govtic.test/', async route => {{
      await route.fulfill({{ status: 200, contentType: 'text/html', body: {json.dumps(html)} }});
    }});
    await page.goto('http://govtic.test/');
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    await page.addStyleTag({{ content: {json.dumps(session_css)} }});
    await page.addScriptTag({{ content: {json.dumps(theme_js)} }});
    return await page.evaluate(() => {{
      const dialog = document.getElementById('session-dialog');
      dialog.showModal();
      const measure = mode => {{
        window.govticTheme.setTheme(mode);
        const styles = getComputedStyle(dialog);
        return {{
          theme: document.documentElement.dataset.theme,
          color: styles.color,
          backgroundColor: styles.backgroundColor,
        }};
      }};
      return {{ light: measure('light'), dark: measure('dark') }};
    }});
"""
    )
    assert result["light"]["theme"] == "light"
    assert result["dark"]["theme"] == "dark"

    light_ratio = _wcag_contrast_ratio(result["light"]["color"], result["light"]["backgroundColor"])
    dark_ratio = _wcag_contrast_ratio(result["dark"]["color"], result["dark"]["backgroundColor"])
    assert light_ratio >= 4.5, f"Light-mode session dialog contrast too low: {light_ratio:.2f}:1"
    assert dark_ratio >= 4.5, (
        f"Dark-mode session dialog contrast too low: {dark_ratio:.2f}:1 "
        f"({result['dark']['color']} on {result['dark']['backgroundColor']})"
    )


@pytest.mark.browser
def test_t1_15_05_process_diagram_esm_pipeline_clean_execution():
    """build-process-diagrams.mjs --check --key=guiding-documents exits 0 with zero ESM warnings."""
    _require_node_module("esbuild")
    _require_node_module("@playwright/test")
    proc = subprocess.run(
        ["node", "frontend/build-process-diagrams.mjs", "--check", "--key=guiding-documents"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"Diagram check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "Validated 1 diagrams" in proc.stdout
    assert "MODULE_TYPELESS_PACKAGE_JSON" not in proc.stderr


@pytest.mark.browser
def test_t1_15_06_client_js_syntax_and_runtime_dom_class_styling():
    """All frontend/static JS files pass node --check, and JS-created help/status nodes use styled CSS classes."""
    _require_node_module("@playwright/test")
    js_files = (
        sorted((REPO_ROOT / "frontend").glob("*.js"))
        + sorted((REPO_ROOT / "frontend").glob("*.mjs"))
        + sorted((REPO_ROOT / "static" / "js").glob("*.js"))
    )
    assert len(js_files) >= 50
    for path in js_files:
        proc = subprocess.run(
            ["node", "--check", str(path)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"Syntax error in {path}: {proc.stderr}"

    igov_css = (REPO_ROOT / "static" / "css" / "igovmanager.css").read_text(encoding="utf-8")
    alignment_js = (REPO_ROOT / "static" / "js" / "action-alignment.js").read_text(encoding="utf-8")
    indicator_js = (REPO_ROOT / "static" / "js" / "indicator-scope.js").read_text(encoding="utf-8")
    gantt_js = (REPO_ROOT / "static" / "js" / "gantt-editor.js").read_text(encoding="utf-8")

    result = _run_playwright(
        f"""
    await page.setContent(`
      <body style="color: rgb(39, 46, 57); font-size: 16px;">
        <form id="alignment-form">
          <select id="id_alignment_level" data-cleared="Alignment cleared">
            <option value="S">Strategic</option>
            <option value="T">Tactical</option>
          </select>
          <select id="id_alignment_objective">
            <option value="">--</option>
            <option value="S:1" selected>Obj 1</option>
          </select>
          <select id="id_goal">
            <option value="">--</option>
            <option value="G1" data-objective="S:1" selected>Goal 1</option>
          </select>
          <select id="id_solution" data-solution-choices="{{}}">
            <option value="">--</option>
          </select>
        </form>
        <form id="indicator-form">
          <select id="id_target_kind" data-level-message="Restricted" data-unit-message="Unit: %(unit)s">
            <option value="">--</option>
            <option value="institutional_objective">Inst Obj</option>
          </select>
          <select id="id_management_level">
            <option value="STRATEGIC">Strategic</option>
            <option value="TACTICAL" selected>Tactical</option>
          </select>
          <select id="id_unit"><option value="">--</option></select>
        </form>
        <section class="project-timeline">
          <div data-gantt-editor-toolbar data-simulate-url="/sim/">
            <input type="hidden" name="csrfmiddlewaretoken" value="tok">
            <button type="button" data-gantt-edit>Edit</button>
            <div data-gantt-edit-actions hidden>
              <button type="button" data-gantt-new>New</button>
              <button type="button" data-gantt-undo>Undo</button>
              <button type="button" data-gantt-redo>Redo</button>
              <button type="button" data-gantt-review>Review</button>
              <button type="button" data-gantt-discard>Discard</button>
              <button type="button" data-gantt-help>Help</button>
            </div>
            <select data-gantt-scale><option value="Day" selected>Day</option></select>
            <button type="button" data-gantt-start>Start</button>
            <button type="button" data-gantt-today>Today</button>
          </div>
          <div data-gantt-editor-message></div>
          <div data-gantt-selection></div>
          <div class="project-gantt-layout"></div>
        </section>
        <script id="project-gantt-editor-data" type="application/json">{{
          "project": "p1", "can_edit": true, "can_create": true, "start": "2026-01-01", "end": "2026-12-31",
          "today": "2026-06-01", "users": [], "roles": [], "capabilities": [], "dependencies": [],
          "tasks": [{{
            "id": "t1", "title": "Task 1", "start": "2026-06-01", "end": "2026-06-05", "type": "ACTIVITY",
            "status": "TODO", "parent": null, "assignee": null,
            "capabilities": {{"manage": true, "dates": true, "assign": true, "transitions": []}}
          }}],
          "new_task_capabilities": {{"manage": true, "dates": true, "assign": true, "transitions": []}}
        }}</script>
        <script id="project-gantt-data" type="application/json">[{{"id": "t1", "url": "/manage/tasks/t1/"}}]</script>
        <script id="project-calendar-data" type="application/json">[]</script>
      </body>
    `);
    await page.addStyleTag({{ content: {json.dumps(igov_css)} }});
    await page.evaluate(() => {{
      window.gettext = s => s;
      window.ngettext = (s, p, n) => n === 1 ? s : p;
      window.interpolate = (s, o) => s.replace(/%\\((\\w+)\\)s/g, (_, k) => o[k] ?? '');
      window.GovActionUI = {{ setIcon() {{}}, dispose() {{}}, initialize() {{}} }};
      window.govticLocale = {{ language: 'en', date: d => d.toISOString().slice(0, 10) }};
      window.GanttRowWindow = class {{
        select() {{ return false; }}
        slice(rows) {{ return rows; }}
      }};
      window.GanttGroups = {{
        dimensions() {{ return {{ headerHeight: 40, rowHeight: 38, options: {{}} }}; }},
        render() {{}},
        syncRows() {{}},
      }};
      window.GanttDependencies = {{ render() {{}} }};
      window.Gantt = function(host) {{
        const container = document.createElement('div');
        container.className = 'gantt-container';
        host.append(container);
        this.$container = container;
        this.$svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        this.options = {{ bar_height: 24 }};
        this.bars = [];
        this.set_scroll_position = () => {{}};
        this.scroll_current = () => {{}};
      }};
    }});
    await page.addScriptTag({{ content: {json.dumps(alignment_js)} }});
    await page.addScriptTag({{ content: {json.dumps(indicator_js)} }});
    await page.addScriptTag({{ content: {json.dumps(gantt_js)} }});

    return await page.evaluate(() => {{
      const level = document.getElementById('id_alignment_level');
      level.value = 'T';
      level.dispatchEvent(new Event('change'));

      const alignNote = document.getElementById('alignment-level-note');
      const alignSolutionNote = document.getElementById('id_solution').nextElementSibling;
      const indNote = document.getElementById('indicator-scope-note');

      document.querySelector('[data-gantt-edit]').click();
      document.querySelector('[data-gantt-row="t1"]').click();
      const depBtn = [...document.querySelectorAll('[data-gantt-selection] button')].find(
        b => b.textContent.includes('Dependencies')
      );
      depBtn.click();
      const lagHelp = document.getElementById('gantt-lag-help');

      const inspect = el => {{
        const cs = getComputedStyle(el);
        return {{
          className: el.className,
          fontSize: cs.fontSize,
          color: cs.color,
        }};
      }};
      return {{
        bodyColor: getComputedStyle(document.body).color,
        bodyFontSize: getComputedStyle(document.body).fontSize,
        alignNote: inspect(alignNote),
        alignSolutionNote: inspect(alignSolutionNote),
        indNote: inspect(indNote),
        lagHelp: inspect(lagHelp),
      }};
    }});
"""
    )
    unstyled_legacy = {"form-text", "text-warning-emphasis", "ui-help"}
    for key in ("alignNote", "alignSolutionNote", "indNote", "lagHelp"):
        classes = set(result[key]["className"].split())
        assert not (classes & unstyled_legacy), (
            f"{key} uses unstyled legacy class(es): {sorted(classes & unstyled_legacy)} "
            f"(full className={result[key]['className']!r})"
        )
        assert (
            result[key]["color"] != result["bodyColor"] or result[key]["fontSize"] != result["bodyFontSize"]
        ), f"{key} did not receive distinct hint/warning CSS styling: {result[key]}"


# ---------------------------------------------------------------------------
# Feature #16 — Templates, Template Tags & UI Components (Tier 1)
# ---------------------------------------------------------------------------


def test_t1_16_01_all_project_templates_compile_cleanly():
    """Every HTML template across templates/, core/templates/, and governance/templates/ compiles cleanly."""
    compiled = 0
    for root in TEMPLATE_ROOTS:
        for template_path in sorted(root.rglob("*.html")):
            rel = template_path.relative_to(root).as_posix()
            tpl = loader.get_template(rel)
            assert tpl is not None
            compiled += 1
    assert compiled >= 440


@pytest.mark.django_db
def test_t1_16_02_public_portal_and_login_base_layout(client):
    """Public portal and login pages render base.html layout, pre-paint theme.js, locale-config, and preferences."""
    home = client.get(reverse("public:home"))
    assert home.status_code == 200
    home_html = home.content.decode("utf-8")
    assert '<html lang="en"' in home_html
    assert home_html.index("js/theme.js") < home_html.index("css/igovmanager.css")
    assert 'id="locale-config"' in home_html
    assert reverse("public:services") in home_html
    assert reverse("public:processes") in home_html
    assert reverse("public:contracts") in home_html
    for choice in ("light", "dark", "system"):
        assert f'data-theme-choice="{choice}"' in home_html
    for density in ("comfortable", "compact"):
        assert f'data-density-choice="{density}"' in home_html
    assert "session-lifetime.css" not in home_html

    login = client.get(reverse("login"))
    assert login.status_code == 200
    login_html = login.content.decode("utf-8")
    assert '<form method="post"' in login_html
    assert 'name="username"' in login_html
    assert 'name="password"' in login_html
    assert '<details class="login-totp' in login_html
    assert "session-lifetime.css" not in login_html


@pytest.mark.django_db
def test_t1_16_03_management_shell_theme_and_density_persistence(client, user_factory, unit):
    """Persisted theme and density preferences render onto <html> in management/base.html."""
    user = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(user)

    pref_url = reverse("set-display-preferences")
    pref_resp = client.post(pref_url, {"theme": "dark", "density": "compact"})
    assert pref_resp.status_code == 204

    mgmt = client.get(reverse("management:index"), follow=True)
    assert mgmt.status_code == 200
    html = mgmt.content.decode("utf-8")
    assert f'data-preferences-url="{pref_url}"' in html
    assert 'data-theme-choice="dark"' in html
    assert 'data-density="compact"' in html
    assert "css/session-lifetime.css" in html
    assert 'id="notification-drawer"' in html
    assert 'class="ui-spinner"' in html


@pytest.mark.django_db
def test_t1_16_04_management_detail_pages_render_expected_markup(client, user_factory, unit):
    """Key management detail pages render HTTP 200 with expected structural/UI markup under valid RBAC."""
    # 1. Export detail (PROCESSING) & Import detail (PROCESSING)
    contract_mgr = user_factory(role=Role.CONTRACT_MANAGER, unit=None, username="e4_t1_contract_mgr")
    client.force_login(contract_mgr)

    export_req = ExportRequest.objects.create(
        requested_by=contract_mgr,
        format=ExportFormat.CSV,
        resource="CONTRACTS",
        status=ExportStatus.PROCESSING,
    )
    export_resp = client.get(reverse("management:export-detail", args=[export_req.pk]))
    assert export_resp.status_code == 200
    export_html = export_resp.content.decode("utf-8")
    assert 'id="export-status"' in export_html
    assert 'hx-trigger="every 2s"' in export_html

    batch = ImportBatch.objects.create(
        original_name="contracts-e4.csv",
        status=ImportStatus.PROCESSING,
        source_hash="e4-tier1-hash-001",
        uploaded_by=contract_mgr,
    )
    import_resp = client.get(reverse("management:import-detail", args=[batch.pk]))
    assert import_resp.status_code == 200
    import_html = import_resp.content.decode("utf-8")
    assert 'id="import-status-summary"' in import_html
    assert "ui-tone-info" in import_html

    # 2. Topology
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username="e4_t1_architect")
    client.force_login(architect)
    TopologyNode.objects.create(kind=NodeKind.BUSINESS_SERVICE, label="Core Portal Node", unit=unit)
    topo_resp = client.get(reverse("management:topology"))
    assert topo_resp.status_code == 200
    topo_html = topo_resp.content.decode("utf-8")
    assert 'id="topology-graph"' in topo_html
    assert "data-graph-url=" in topo_html
    assert "data-graph-loading" in topo_html

    # 3. Project Scrum detail (planned sprint blocked by an active sprint) & Task detail (closed pool)
    proj_mgr = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="e4_t1_proj_mgr")
    client.force_login(proj_mgr)
    today = date(2026, 6, 1)
    project = Project.objects.create(
        code="E4-SCRUM-01",
        title="E4 Scrum Project",
        description="Tier 1 Scrum project",
        unit=unit,
        manager=proj_mgr,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        approach=ProjectApproach.SCRUM,
        scrum_enabled=True,
        planned_start=today,
        planned_end=today + timedelta(days=90),
        status=ProjectStatus.PLANNED,
        created_by=proj_mgr,
    )
    Sprint.objects.create(
        project=project,
        title="Sprint 1 Active",
        start_date=today,
        end_date=today + timedelta(days=14),
        state=SprintState.ACTIVE,
    )
    planned_sprint = Sprint.objects.create(
        project=project,
        title="Sprint 2 Planned",
        start_date=today + timedelta(days=15),
        end_date=today + timedelta(days=29),
        state=SprintState.PLANNED,
    )
    scrum_resp = client.get(
        reverse("management:project-scrum-detail", args=[project.pk, "sprints", planned_sprint.pk])
    )
    assert scrum_resp.status_code == 200
    scrum_html = scrum_resp.content.decode("utf-8")
    assert 'id="sprint-start-blocked"' in scrum_html
    assert "Sprint 1 Active" in scrum_html

    pm_role = AccessRole.objects.get(pk=Role.PROJECT_MANAGER)
    pool_task = Task.objects.create(
        title="E4 Pool Task",
        description="Standalone task in closed pool",
        unit=unit,
        structure_type=TaskStructure.ACTIVITY,
        status=TaskStatus.TODO,
        required_role=pm_role,
    )
    task_resp = client.get(reverse("management:task-detail", args=[pool_task.pk]))
    assert task_resp.status_code == 200
    task_html = task_resp.content.decode("utf-8")
    assert "E4 Pool Task" in task_html
    assert "Task pool policies" in task_html

    # 4. Risk detail with cause factor
    gov_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="e4_t1_gov_mgr")
    client.force_login(gov_mgr)
    risk_category = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY).first()
    assert risk_category is not None
    risk = GovernanceRisk.objects.create(
        code="E4-RSK-01",
        title="E4 Tier 1 Risk",
        description="Risk event description",
        category=risk_category,
        unit=unit,
        owner=gov_mgr,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Mitigate controls",
        next_review=today + timedelta(days=60),
    )
    RiskFactor.objects.create(
        risk=risk,
        role=RiskFactorRole.CAUSE,
        source=RiskFactorSource.INTERNAL,
        description="Unpatched dependency configuration",
    )
    risk_resp = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert risk_resp.status_code == 200
    risk_html = risk_resp.content.decode("utf-8")
    assert 'id="risk-factors-title"' in risk_html
    assert "Unpatched dependency configuration" in risk_html
    assert "Internal" in risk_html


@pytest.mark.django_db
def test_t1_16_05_custom_template_tags_and_filters_happy_path(unit):
    """Custom tags and filters from igovmanager, compliance_lifecycle, analysis_scope, and module_access render cleanly."""
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["indicators"]})
    contract_url = reverse("management:contract-list")
    request = RequestFactory().get(contract_url, {"sort": "code", "page": "2"})
    request.resolver_match = resolve(contract_url)
    request.module_availability = availability_for_request(request)
    request.analysis_scope = SimpleNamespace(parameters=lambda: {"scope_unit": str(unit.pk)})

    archived_finding = ComplianceFinding(program=ComplianceProgram(status="ARCHIVED"))
    followup_dict = {
        "owner": "assigned",
        "classification": "done",
        "risks": "linked",
        "disposition": "decided",
        "actions": "clear",
        "verification": "verified",
        "response": "not_required",
    }

    tpl = Template(
        "{% load igovmanager compliance_lifecycle %}"
        '<div id="term">{% term "baseline" %}</div>'
        '<div id="icon">{% action_icon "check" %}</div>'
        '<div id="code">{{ code|record_code }}</div>'
        '<div id="due">{{ due_date|due_hint }}</div>'
        '<div id="slash">{{ slash_val|break_after_slash }}</div>'
        '<div id="money">{{ money_val|breakable_money }}</div>'
        '<div id="status">{{ "COMPLETED"|status_class }}</div>'
        '<div id="init">{{ "Alice Bob"|initials }}</div>'
        '<div id="date">{{ dt|localized_date }}</div>'
        '<table><thead><tr>{% sort_header "code" "Code" %}</tr></thead></table>'
        '<a id="nav" {% nav_attrs "contract-list" base_class="ui-tab" %}>Contracts</a>'
        '{% with fs=followup|followup_summary %}<div id="fs">{{ fs.items|length }}:{{ fs.next }}</div>{% endwith %}'
        '<div id="arch">{{ finding|archive_status:"Open" }}</div>'
        '<div id="scope_url">{% scope_link %}{{ contract_url }}{% endscope_link %}</div>'
        '<div id="scope_inputs">{% scope_fields %}</div>'
        '<div id="mod_on">{% module_link "management:contract-list" %}<a href="{{ contract_url }}">Contracts</a>{% endmodule_link %}</div>'
        '<div id="mod_off_unwrap">{% module_link "management:indicator-list" %}<a href="/manage/indicators/">Indicators</a>{% endmodule_link %}</div>'
        '<div id="mod_off_hide">{% module_link "management:indicator-list" hide %}<a href="/manage/indicators/">Hidden</a>{% endmodule_link %}</div>'
    )
    ctx = Context(
        {
            "request": request,
            "contract_url": contract_url,
            "code": "CTR-2026/01",
            "due_date": timezone.localdate() + timedelta(days=1),
            "slash_val": "2026/001/TIC",
            "money_val": Decimal("1234.50"),
            "dt": date(2026, 6, 15),
            "followup": followup_dict,
            "finding": archived_finding,
        }
    )
    rendered = tpl.render(ctx)

    assert 'class="ui-term"' in rendered
    assert '<svg class="icon"' in rendered
    assert '<span class="record-code" translate="no">CTR-2026/01</span>' in rendered
    assert '<span class="due-hint is-soon">' in rendered
    assert "2026/<wbr>001/<wbr>TIC" in rendered
    assert "<wbr>" in rendered
    assert '<div id="status">success</div>' in rendered
    assert '<div id="init">AB</div>' in rendered
    assert 'aria-sort="ascending"' in rendered
    assert "page=" not in rendered.split('aria-sort="ascending"')[1].split("</th>")[0]
    assert 'class="ui-tab active" aria-current="page"' in rendered
    assert '<div id="fs">5:None</div>' in rendered
    assert "Status at archiving: Open" in rendered
    assert f"scope_unit={unit.pk}" in rendered
    assert f'<input type="hidden" name="scope_unit" value="{unit.pk}">' in rendered
    assert f'<div id="mod_on"><a href="{contract_url}">Contracts</a></div>' in rendered
    assert '<div id="mod_off_unwrap">Indicators</div>' in rendered
    assert '<div id="mod_off_hide"></div>' in rendered
