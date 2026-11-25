from __future__ import annotations

import re
import shutil
import subprocess
import textwrap
from types import SimpleNamespace

import pytest
from django import forms
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve, reverse
from django.utils import translation

from core.models import ModuleConfiguration, Role, RoleAssignment
from core.module_access import availability_for_request
from tests.support import compliance as compliance_cases
from tests.support.action_ui import render_action_pages
from tests.support.grc_integration import finding_case as _fixture_finding_case
from tests.support.grc_integration import local_baseline as _fixture_local_baseline
from tests.support.paths import REPO_ROOT
from tests.support.planning import _cycle

finding_case = _fixture_finding_case
local_baseline = _fixture_local_baseline
catalog_factory = compliance_cases.catalog_factory


def _run_node(script: str) -> str:
    if shutil.which("node") is None:
        pytest.skip("Node.js runtime not installed in test environment.")
    if "esbuild" in script and not (REPO_ROOT / "node_modules" / "esbuild").exists():
        pytest.skip("esbuild node_module not installed in test environment.")
    result = subprocess.run(
        ["node", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"Node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    return result.stdout.strip()


@pytest.mark.django_db
def test_t01_action_ui_fixture_preserves_segregation_rule_semantics():
    pages = render_action_pages()
    rules_html = pages["rules"]
    assert "Requester" in rules_html
    assert "Approver" in rules_html


@pytest.mark.django_db
def test_f01_module_link_unwraps_wrapped_anchors_and_templates_render_balanced_html():
    ModuleConfiguration.objects.update_or_create(
        pk=1,
        defaults={"disabled_keys": ["indicators", "finance"]},
    )
    request = RequestFactory().get("/manage/")
    request.resolver_match = resolve("/manage/")
    request.user = AnonymousUser()
    request.module_availability = availability_for_request(request)
    ctx = Context({"request": request})

    wrapped = Template(
        "{% load module_access %}"
        '{% module_link "management:indicator-list" %}'
        '<p class="mt-4"><a href="/manage/indicators/">View all process indicators</a></p>'
        "{% endmodule_link %}"
    ).render(ctx)
    assert wrapped == '<p class="mt-4">View all process indicators</p>'
    assert "<a" not in wrapped and "</a>" not in wrapped

    empty_rendered = Template(
        '{% load module_access %}{% module_link "management:indicator-list" %}{% endmodule_link %}'
    ).render(ctx)
    assert empty_rendered == ""

    plain_rendered = Template(
        '{% load module_access %}{% module_link "management:indicator-list" %}<span>Plain text</span>{% endmodule_link %}'
    ).render(ctx)
    assert plain_rendered == "<span>Plain text</span>"

    hidden_rendered = Template(
        '{% load module_access %}{% module_link "management:indicator-list" hide %}'
        '<a href="/manage/indicators/">Indicators</a>{% endmodule_link %}'
    ).render(ctx)
    assert hidden_rendered == ""

    monitoring_html = render_to_string(
        "management/_process_monitoring.html",
        {
            "request": request,
            "process": SimpleNamespace(
                pk="00000000-0000-0000-0000-000000000001", code="PRC-01", review_overdue=False
            ),
            "deviation_count": 0,
            "measurement_gap_count": 0,
            "supporting_workflows": [],
            "monitoring_rows": [],
            "can_create_indicator": False,
        },
    )
    assert "View all process indicators" in monitoring_html
    assert monitoring_html.count("<a ") == monitoring_html.count("</a>")

    appropriation = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000002",
        code="APP-01",
        title="Infrastructure Appropriation",
        unit=SimpleNamespace(code="IT", name="IT"),
        cycle=SimpleNamespace(year=2026, get_status_display="Open"),
        expense_nature=SimpleNamespace(code="339040", name="ICT Services"),
        budget_action="2000",
        funding_source="0100",
        initial_amount=0,
        supplemented_amount=0,
        cancelled_amount=0,
        current_dotation=0,
        committed_amount=0,
        available_dotation=0,
        settled_amount=0,
        paid_amount=0,
    )
    appropriation_html = render_to_string(
        "management/finance_appropriation_detail.html",
        {
            "request": request,
            "csrf_token": "tok",
            "appropriation": appropriation,
            "movements": [],
            "contracts": [],
            "entries": [],
            "forecasts": [],
            "can_edit": True,
        },
    )
    assert "Add expected expense" in appropriation_html
    assert "finance-forecast-create" not in appropriation_html
    assert appropriation_html.count("<a ") == appropriation_html.count("</a>")

    projection_html = render_to_string(
        "management/finance_projection.html",
        {
            "request": request,
            "csrf_token": "tok",
            "year": 2026,
            "basis": "accrual",
            "basis_choices": [("accrual", "Accrual")],
            "can_adjust": True,
            "data": {
                "months": [],
                "rows": [],
                "monthly_totals": [],
                "monthly_cumulative": [],
                "grand_total": 0,
            },
        },
    )
    assert "Add expected expense without a contract" in projection_html
    assert "finance-forecast-create" not in projection_html
    assert projection_html.count("<a ") == projection_html.count("</a>")


def test_f02_and_f12_bpm_templates_and_editor_support_multi_instance_i18n_and_non_json_errors():
    request = RequestFactory().get("/manage/")
    request.resolver_match = resolve("/manage/")
    request.user = AnonymousUser()
    combined = Template(
        '{% include "management/_process_model_viewer.html" %}'
        '{% include "management/_process_diagram.html" %}'
    ).render(
        Context(
            {
                "request": request,
                "viewer": {"xml": "<definitions id='operational'/>", "editable": False},
                "editor_config": {"xml": "<definitions id='reference'/>", "editable": False},
                "reference_document": SimpleNamespace(key="incident-management"),
            }
        )
    )
    assert combined.count("data-bpm-editor") == 2
    script_ids = re.findall(r'<script id="([^"]+)" type="application/json">', combined)
    assert script_ids == ["bpm-viewer-config", "bpm-diagram-config"]
    assert len(script_ids) == len(set(script_ids))

    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const vm = require('node:vm');
            const esbuild = require('esbuild');

            // Bundle frontend/bpm-editor.js with lightweight bpmn-js stubs to verify runtime behavior.
            const stubPlugin = {
              name: 'bpm-stubs',
              setup(build) {
                build.onResolve({ filter: /\\.css$/ }, args => ({ path: args.path, namespace: 'css-stub' }));
                build.onLoad({ filter: /.*/, namespace: 'css-stub' }, () => ({ contents: '' }));
                build.onResolve({ filter: /^(bpmn-js|bpmnlint|@bpmn-io)/ }, args => ({ path: args.path, namespace: 'bpmn-stub' }));
                build.onLoad({ filter: /.*/, namespace: 'bpmn-stub' }, args => {
                  if (args.path.includes('BpmnFactory')) {
                    return { contents: 'export default function BpmnFactory() {} BpmnFactory.prototype._ensureId = function() {};' };
                  }
                  if (args.path.includes('properties-panel')) {
                    return { contents: 'export const BpmnPropertiesPanelModule = {}; export const BpmnPropertiesProviderModule = {};' };
                  }
                  return {
                    contents: `
                      export default class FakeBpmn {
                        constructor(opts) {
                          this.opts = opts;
                          this.handlers = {};
                          globalThis.__mountedEditors.push(this);
                        }
                        on(evt, cb) { (this.handlers[evt] ||= []).push(cb); }
                        async importXML(xml) { this.importedXML = xml; }
                        async saveXML() { return { xml: this.importedXML || '<xml/>' }; }
                        get(service) {
                          if (service === 'canvas') {
                            return {
                              viewbox: (vb) => vb || { inner: { x: 0, y: 0, width: 100, height: 100 }, outer: { width: 400, height: 300 } },
                              getContainer: () => ({ querySelector: () => null }),
                              addMarker: () => {},
                              resized: () => {},
                              zoom: () => 1,
                            };
                          }
                          if (service === 'elementRegistry') return { get: () => null };
                          if (service === 'overlays') return { add: () => {} };
                          if (service === 'linting') return { update: () => {} };
                          if (service === 'palette') return { close: () => {}, toggle: () => {} };
                          return {};
                        }
                      }
                    `,
                  };
                });
                build.onResolve({ filter: /^\\.\\/(bpm-properties|process-diagram-builder)/ }, args => ({ path: args.path, namespace: 'local-stub' }));
                build.onLoad({ filter: /.*/, namespace: 'local-stub' }, () => ({
                  contents: 'export default function ExecutionProperties() {} export const graphToBpmn = g => "<graph/>";',
                }));
              },
            };

            const makeEl = (attrs = {}) => {
              const listeners = {};
              const classes = new Set();
              const attributes = new Map();
              return {
                dataset: { ...(attrs.dataset || {}) },
                textContent: attrs.textContent || '',
                value: attrs.value || '',
                disabled: false,
                hidden: false,
                clientWidth: 800,
                classList: {
                  add(cls) { classes.add(cls); },
                  remove(cls) { classes.delete(cls); },
                  toggle(cls, force) { if (force) classes.add(cls); else classes.delete(cls); },
                  contains(cls) { return classes.has(cls); },
                },
                setAttribute(name, value) { attributes.set(name, String(value)); },
                getAttribute(name) { return attributes.get(name) ?? null; },
                removeAttribute(name) { attributes.delete(name); },
                addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
                trigger(type, ev = {}) { return Promise.all((listeners[type] || []).map(fn => fn(ev))); },
                querySelector(sel) { return (attrs.children || {})[sel] || null; },
                querySelectorAll(sel) { return (attrs.childrenAll || {})[sel] || []; },
                closest() { return docScope; },
              };
            };

            const status1 = makeEl();
            const fit1 = makeEl();
            const editor1 = makeEl({
              dataset: { ready: 'Ready 1', loadError: 'Err 1' },
              children: {
                'script[type="application/json"], [data-bpm-config]': { textContent: JSON.stringify({ xml: '<bpmn-one/>', editable: false }) },
                '[data-bpm-status]': status1,
                '[data-bpm-canvas]': makeEl(),
                '[data-bpm-fit]': fit1,
              },
            });

            const status2 = makeEl();
            const save2 = makeEl();
            const import2 = makeEl();
            const editor2 = makeEl({
              dataset: { ready: 'Ready 2', loadError: 'Err 2', failed: 'Save failed cleanly.', saved: 'Saved.' },
              children: {
                'script[type="application/json"], [data-bpm-config]': { textContent: JSON.stringify({ xml: '<bpmn-two/>', editable: true, url: '/save', version: 1 }) },
                '[data-bpm-status]': status2,
                '[data-bpm-save]': save2,
                '[data-bpm-import]': import2,
                '[data-bpm-canvas]': makeEl(),
                '[data-bpm-properties]': makeEl(),
                '[data-bpm-fit]': makeEl(),
              },
            });

            const docListeners = {};
            const docScope = {
              querySelector(sel) {
                if (sel === '[name="csrfmiddlewaretoken"]') return { value: 'csrf-tok' };
                return null;
              },
              querySelectorAll(sel) {
                if (sel === '[data-bpm-editor]') return [editor1, editor2];
                return [];
              },
              getElementById(id) {
                if (id === 'bpm-translations') {
                  return { textContent: JSON.stringify({ 'BPMN: maximum 2 MB.': 'BPMN: no máximo 2 MB.' }) };
                }
                return null;
              },
              addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
            };

            (async () => {
              // Verify real esbuild bundling of both frontend entrypoints succeeds in-memory without writing to disk.
              for (const entry of ['frontend/bpm-editor.js', 'frontend/searchable-select.js']) {
                const built = await esbuild.build({
                  entryPoints: [entry],
                  bundle: true,
                  write: false,
                  outfile: 'memory-bundle.js',
                  loader: { '.woff': 'file', '.woff2': 'file', '.ttf': 'file', '.eot': 'file', '.svg': 'file' },
                });
                assert.equal(built.errors.length, 0);
                assert.ok(built.outputFiles.length >= 1);
              }

              const bundled = (await esbuild.build({
                entryPoints: ['frontend/bpm-editor.js'],
                bundle: true,
                write: false,
                format: 'iife',
                plugins: [stubPlugin],
              })).outputFiles[0].text;

              const saveRequests = [];
              const origin = 'http://localhost';
              const ctx = {
                __mountedEditors: [],
                document: docScope,
                window: { addEventListener() {}, location: { origin, href: `${origin}/model/`, assign() {} } },
                URL,
                Blob,
                Promise,
                setTimeout,
                clearTimeout,
                fetch: async (url, options) => {
                  saveRequests.push([url, options]);
                  return { ok: false, status: 502, redirected: false, headers: { get: () => 'text/html' } };
                },
              };
              vm.runInNewContext(bundled, ctx);
              await new Promise(r => setTimeout(r, 20));

              assert.equal(ctx.__mountedEditors.length, 2);
              assert.equal(ctx.__mountedEditors[0].importedXML, '<bpmn-one/>');
              assert.equal(ctx.__mountedEditors[1].importedXML, '<bpmn-two/>');
              assert.equal(editor1.dataset.bpmInitialized, 'true');
              assert.equal(editor2.dataset.bpmInitialized, 'true');

              // Re-firing htmx:load must be idempotent (no duplicate mount).
              docListeners['htmx:load'][0]({ detail: { elt: docScope } });
              assert.equal(ctx.__mountedEditors.length, 2);

              // F-12: >2 MB import uses translated string.
              await import2.trigger('change', { target: { files: [{ size: 2500000 }] } });
              assert.equal(status2.textContent, 'BPMN: no máximo 2 MB.');
              assert.equal(status2.classList.contains('bpm-error'), true);

              // F-12: Non-JSON 502 response on save surfaces clean fallback message instead of SyntaxError.
              await save2.trigger('click');
              assert.equal(saveRequests.length, 1);
              assert.equal(saveRequests[0][0], `${origin}/save`);
              assert.equal(saveRequests[0][1].headers['X-CSRFToken'], 'csrf-tok');
              assert.equal(status2.textContent, 'Save failed cleanly.');
              assert.ok(!status2.textContent.includes('Unexpected token'));
              assert.equal(editor2.getAttribute('aria-busy'), null);
              assert.equal(save2.getAttribute('aria-busy'), null);
              console.log('OK');
            })().catch(err => { console.error(err); process.exit(1); });
            """
        )
    )
    assert output == "OK"


def test_f03_project_task_dialog_htmx_hooks_tab_focus_and_escape_popover():
    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');

            const source = fs.readFileSync('static/js/project-task-dialog.js', 'utf8');
            const events = [];

            class MiniEvent {
              constructor(type, opts = {}) {
                this.type = type;
                this.bubbles = Boolean(opts.bubbles);
                this.detail = opts.detail;
                this.key = opts.key || '';
                this.defaultPrevented = false;
                this.propagationStopped = false;
                this.target = opts.target || null;
              }
              preventDefault() { this.defaultPrevented = true; }
              stopPropagation() { this.propagationStopped = true; }
            }

            const makeNode = (tag, props = {}) => {
              const listeners = {};
              const node = {
                tagName: tag.toUpperCase(),
                id: props.id || '',
                className: props.className || '',
                dataset: { ...(props.dataset || {}) },
                attributes: { ...(props.attributes || {}) },
                children: [],
                parentElement: null,
                open: Boolean(props.open),
                hidden: Boolean(props.hidden),
                disabled: false,
                inert: false,
                textContent: props.textContent || '',
                href: props.href || '',
                action: props.action || '',
                classList: {
                  contains(cls) { return (node.className || '').split(/\\s+/).includes(cls); },
                },
                setAttribute(k, v) { node.attributes[k] = String(v); },
                getAttribute(k) { return node.attributes[k] ?? null; },
                removeAttribute(k) { delete node.attributes[k]; },
                hasAttribute(k) { return Object.prototype.hasOwnProperty.call(node.attributes, k); },
                append(...kids) {
                  for (const k of kids) { k.parentElement = node; node.children.push(k); }
                },
                prepend(...kids) {
                  for (const k of kids.reverse()) { k.parentElement = node; node.children.unshift(k); }
                },
                replaceChildren(...kids) {
                  node.children = [];
                  node.append(...kids);
                },
                remove() {
                  if (node.parentElement) {
                    node.parentElement.children = node.parentElement.children.filter(c => c !== node);
                    node.parentElement = null;
                  }
                },
                contains(other) {
                  let cur = other;
                  while (cur) { if (cur === node) return true; cur = cur.parentElement; }
                  return false;
                },
                closest(sel) {
                  let cur = node;
                  while (cur) { if (matches(cur, sel)) return cur; cur = cur.parentElement; }
                  return null;
                },
                querySelector(sel) { return queryAll(node, sel)[0] || null; },
                querySelectorAll(sel) { return queryAll(node, sel); },
                addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
                dispatchEvent(ev) {
                  ev.target ||= node;
                  let cur = node;
                  while (cur) {
                    for (const fn of (cur.__listeners?.[ev.type] || [])) fn(ev);
                    if (!ev.bubbles || ev.propagationStopped) break;
                    cur = cur.parentElement;
                  }
                  return !ev.defaultPrevented;
                },
                focus() { activeElement = node; events.push(`focus:${node.tagName}:${node.id || node.className}`); },
                showModal() { node.open = true; },
                close() { node.open = false; node.dispatchEvent(new MiniEvent('close')); },
              };
              node.__listeners = listeners;
              Object.defineProperty(node, 'innerHTML', {
                set() {
                  const title = makeNode('h2', { id: 'project-task-dialog-title' });
                  const closeBtn = makeNode('button', { className: 'ui-button', attributes: { 'data-task-dialog-close': '' } });
                  const header = makeNode('div', { className: 'project-task-dialog-header' });
                  header.append(title, closeBtn);
                  const status = makeNode('div', { attributes: { role: 'status' } });
                  const body = makeNode('div', { className: 'project-task-dialog-body' });
                  node.replaceChildren(header, status, body);
                },
              });
              return node;
            };

            function matchesSingle(el, s) {
              s = s.trim();
              if (s === 'script') return el.tagName === 'SCRIPT';
              if (s === 'form') return el.tagName === 'FORM';
              if (s === 'summary') return el.tagName === 'SUMMARY';
              if (s === 'a[href]') return el.tagName === 'A' && Boolean(el.getAttribute('href') || el.href);
              if (s === 'dialog') return el.tagName === 'DIALOG';
              if (s === '#project-task-dialog-title') return el.id === 'project-task-dialog-title';
              if (s === '[data-task-dialog-close]') return el.hasAttribute('data-task-dialog-close');
              if (s === '[role=status]') return el.getAttribute('role') === 'status';
              if (s === '.project-task-dialog-body') return el.classList.contains('project-task-dialog-body');
              if (s === '[data-project-viewport]') return el.hasAttribute('data-project-viewport');
              if (s === '[data-project-task-content]') return el.hasAttribute('data-project-task-content');
              if (s === 'details.workflow-action[open]') return el.tagName === 'DETAILS' && el.classList.contains('workflow-action') && el.open;
              if (s === 'details.sensitive-action[open]') return el.tagName === 'DETAILS' && el.classList.contains('sensitive-action') && el.open;
              if (s === 'details.action-panel[open]') return el.tagName === 'DETAILS' && el.classList.contains('action-panel') && el.open;
              if (s === 'details.filter-options[open]') return el.tagName === 'DETAILS' && el.classList.contains('filter-options') && el.open;
              if (s === 'details[open]:not(.form-section):not(.panel)') {
                return el.tagName === 'DETAILS' && el.open && !el.classList.contains('form-section') && !el.classList.contains('panel');
              }
              return false;
            }
            function matches(el, selector) {
              return selector.split(',').some(part => matchesSingle(el, part));
            }
            function queryAll(root, selector) {
              const out = [];
              const walk = n => {
                for (const c of n.children || []) {
                  if (matches(c, selector)) out.push(c);
                  walk(c);
                }
              };
              walk(root);
              return out;
            }

            let activeElement = null;
            const docRoot = makeNode('div');
            const viewport = makeNode('div', { attributes: { 'data-project-viewport': '' } });
            const taskLink = makeNode('a', {
              href: 'http://gov.test/manage/tasks/11111111-1111-1111-1111-111111111111/',
              attributes: { href: '/manage/tasks/11111111-1111-1111-1111-111111111111/' },
            });
            viewport.append(taskLink);
            docRoot.append(viewport);
            docRoot.addEventListener('keydown', ev => events.push(`doc-keydown:${ev.key}`));
            docRoot.addEventListener('htmx:beforeCleanupElement', () => events.push('htmx:beforeCleanupElement'));
            docRoot.addEventListener('htmx:load', () => events.push('htmx:load'));

            const popoverSummary = makeNode('summary', { id: 'block-summary', textContent: 'Block' });
            const popoverInput = makeNode('textarea', { id: 'block-reason' });
            const popoverDetails = makeNode('details', { className: 'workflow-action', open: true });
            popoverDetails.append(popoverSummary, popoverInput);
            const taskContent = makeNode('div', { attributes: { 'data-project-task-content': '' } });
            taskContent.append(popoverDetails);

            (async () => {
              const ctx = {
                Element: Object,
                CustomEvent: MiniEvent,
                URL,
                CSS: { escape: s => s },
                gettext: s => s,
                location: { origin: 'http://gov.test' },
                DOMParser: class {
                  parseFromString() { return { querySelector: sel => (sel === '[data-project-task-content]' ? taskContent : null) }; }
                },
                fetch: async url => ({ ok: true, status: 200, url, text: async () => '<html></html>' }),
                document: {
                  get activeElement() { return activeElement; },
                  querySelector: sel => queryAll(docRoot, sel)[0] || null,
                  createElement: tag => makeNode(tag),
                },
                window: {
                  confirm: () => true,
                  addEventListener() {},
                  htmx: { process: () => events.push('htmx.process') },
                  GovActionUI: {
                    setIcon: () => {},
                    dispose: () => events.push('GovActionUI.dispose'),
                    initialize: () => events.push('GovActionUI.initialize'),
                  },
                },
              };
              ctx.window.document = ctx.document;
              vm.runInNewContext(source, ctx);

              const clickEv = new MiniEvent('click', { bubbles: true, target: taskLink });
              taskLink.dispatchEvent(clickEv);
              await new Promise(r => setTimeout(r, 20));

              const dialog = viewport.children.find(c => c.tagName === 'DIALOG');
              assert.ok(dialog && dialog.open);
              assert.ok(events.includes('htmx:beforeCleanupElement'));
              assert.ok(events.includes('htmx.process'));
              assert.ok(events.includes('GovActionUI.initialize'));
              assert.ok(events.includes('htmx:load'));

              // Tab must bubble to document for focus trap, whereas 'n' shortcut must stop at dialog.
              const tabEv = new MiniEvent('keydown', { bubbles: true, key: 'Tab', target: popoverInput });
              popoverInput.dispatchEvent(tabEv);
              assert.equal(tabEv.propagationStopped, false);
              assert.ok(events.includes('doc-keydown:Tab'));

              const shortcutEv = new MiniEvent('keydown', { bubbles: true, key: 'n', target: popoverInput });
              popoverInput.dispatchEvent(shortcutEv);
              assert.equal(shortcutEv.propagationStopped, true);
              assert.ok(!events.includes('doc-keydown:n'));

              // Escape with open inner workflow-action details closes ONLY the details and keeps modal open.
              activeElement = popoverInput;
              const escEv = new MiniEvent('keydown', { bubbles: true, key: 'Escape', target: popoverInput });
              popoverInput.dispatchEvent(escEv);
              assert.equal(popoverDetails.open, false);
              assert.equal(dialog.open, true);
              assert.equal(activeElement, popoverSummary);

              // Cancel event with re-opened popover also closes only the popover, then second cancel closes modal.
              popoverDetails.open = true;
              activeElement = popoverInput;
              dialog.dispatchEvent(new MiniEvent('cancel', { target: dialog }));
              assert.equal(popoverDetails.open, false);
              assert.equal(dialog.open, true);

              dialog.dispatchEvent(new MiniEvent('cancel', { target: dialog }));
              assert.equal(dialog.open, false);
              console.log('OK');
            })().catch(err => { console.error(err); process.exit(1); });
            """
        )
    )
    assert output == "OK"


def test_f04_and_f09_searchable_select_standalone_wrapping_and_data_follows_sync():
    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const esbuild = require('esbuild');

            const tomPlugin = {
              name: 'tom-stub',
              setup(build) {
                build.onResolve({ filter: /^tom-select/ }, args => ({ path: args.path, namespace: 'tom' }));
                build.onLoad({ filter: /.*/, namespace: 'tom' }, args => {
                  if (args.path.includes('plugin.js')) return { contents: 'export default function plugin() {}' };
                  return {
                    contents: `
                      export default class FakeTomSelect {
                        static define() {}
                        constructor(select, settings) {
                          this.input = select;
                          this.settings = settings;
                          this.options = {};
                          this.items = [];
                          this.events = {};
                          this.isDisabled = Boolean(select.disabled);
                          this.isRequired = Boolean(select.required);
                          this.refreshCount = 0;
                          for (const opt of select.options) {
                            if (!opt.disabled && (opt.value || settings.allowEmptyOption)) {
                              this.options[opt.value] = { value: opt.value, text: opt.textContent, $option: opt };
                            }
                            if (opt.selected && opt.value) this.items.push(opt.value);
                          }
                          this.control = globalThis.__makeEl('div');
                          this.wrapper = globalThis.__makeEl('div');
                          this.dropdown = globalThis.__makeEl('div');
                          this.dropdown_content = globalThis.__makeEl('div');
                          this.dropdown.append(this.dropdown_content);
                          this.wrapper.append(this.control, this.dropdown);
                          select.after(this.wrapper);
                          select.tomselect = this;
                        }
                        inputState() {}
                        hook() {}
                        on(ev, fn) { (this.events[ev] ||= []).push(fn); }
                        getValue() { return this.input.multiple ? [...this.items] : (this.items[0] || ''); }
                        updateOriginalInput(silent) {
                          for (const opt of this.input.options) opt.selected = false;
                          for (const val of this.items) {
                            const entry = this.options[val];
                            let optEl = entry?.$option;
                            if (!optEl) {
                              optEl = globalThis.__makeEl('option', { value: val, textContent: entry?.text || '' });
                              this.input.append(optEl);
                              if (entry) entry.$option = optEl;
                            }
                            optEl.selected = true;
                          }
                          if (!silent) {
                            this.input.dispatchEvent({ type: 'change' });
                            (this.events.change || []).forEach(fn => fn());
                          }
                        }
                        setValue(val, silent) {
                          this.items = (Array.isArray(val) ? val : [val]).filter(Boolean);
                          this.updateOriginalInput(silent);
                        }
                        clear(silent) {
                          this.items = [];
                          this.updateOriginalInput(silent);
                        }
                        clearActiveOption() {}
                        clearOptions() {
                          const kept = {};
                          for (const id of this.items) if (this.options[id]) kept[id] = this.options[id];
                          this.options = kept;
                        }
                        addOption(data) { this.options[data.value] = { ...data }; }
                        refreshOptions() { this.refreshCount += 1; }
                        sync() {}
                        setTextboxValue() {}
                        close() {}
                        destroy() {
                          (this.events.destroy || []).forEach(fn => fn());
                          delete this.input.tomselect;
                        }
                      }
                    `,
                  };
                });
              },
            };

            const formSectionsSource = fs.readFileSync('static/js/form-sections.js', 'utf8');

            function makeEl(tag, init = {}) {
              const listeners = {};
              const classes = new Set((init.className || '').split(/\\s+/).filter(Boolean));
              const attrs = { ...(init.attrs || {}) };
              const el = {
                tagName: tag.toUpperCase(),
                id: init.id || '',
                name: init.name || '',
                type: init.type || '',
                dataset: { ...(init.dataset || {}) },
                disabled: Boolean(init.disabled),
                required: Boolean(init.required),
                multiple: Boolean(init.multiple),
                selected: Boolean(init.selected),
                defaultSelected: Boolean(init.selected),
                hidden: false,
                textContent: init.textContent || '',
                parentElement: null,
                children: [],
                labels: init.labels || [],
                form: init.form || null,
                get className() { return [...classes].join(' '); },
                set className(v) { classes.clear(); String(v || '').split(/\\s+/).filter(Boolean).forEach(c => classes.add(c)); },
                classList: {
                  add: c => classes.add(c),
                  remove: c => classes.delete(c),
                  contains: c => classes.has(c),
                  toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
                },
                setAttribute(k, v) {
                  attrs[k] = String(v);
                  if (k.startsWith('data-')) {
                    const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
                    el.dataset[camel] = String(v);
                  }
                },
                getAttribute(k) { return attrs[k] ?? null; },
                removeAttribute(k) { delete attrs[k]; },
                hasAttribute(k) {
                  if (k.startsWith('data-')) {
                    const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
                    if (camel in el.dataset) return true;
                  }
                  return Object.prototype.hasOwnProperty.call(attrs, k);
                },
                append(...kids) {
                  for (const k of kids) {
                    if (!k) continue;
                    k.remove?.();
                    k.parentElement = el;
                    el.children.push(k);
                  }
                },
                before(other) {
                  if (!el.parentElement) return;
                  other.remove?.();
                  other.parentElement = el.parentElement;
                  const idx = el.parentElement.children.indexOf(el);
                  el.parentElement.children.splice(idx, 0, other);
                },
                after(other) {
                  if (!el.parentElement) return;
                  other.remove?.();
                  other.parentElement = el.parentElement;
                  const idx = el.parentElement.children.indexOf(el);
                  el.parentElement.children.splice(idx + 1, 0, other);
                },
                remove() {
                  if (!el.parentElement) return;
                  el.parentElement.children = el.parentElement.children.filter(c => c !== el);
                  el.parentElement = null;
                },
                matches(sel) { return matchesSelector(el, sel); },
                closest(sel) {
                  let cur = el;
                  while (cur) { if (matchesSelector(cur, sel)) return cur; cur = cur.parentElement; }
                  return null;
                },
                querySelector(sel) { return queryAll(el, sel)[0] || null; },
                querySelectorAll(sel) { return queryAll(el, sel); },
                addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
                removeEventListener(t, fn) { listeners[t] = (listeners[t] || []).filter(f => f !== fn); },
                dispatchEvent(ev) { (listeners[ev.type] || []).forEach(fn => fn(ev)); },
                setCustomValidity() {},
              };
              if (el.tagName === 'SELECT') {
                let explicitVal = init.value ?? '';
                Object.defineProperty(el, 'options', { get: () => el.children.filter(c => c.tagName === 'OPTION') });
                Object.defineProperty(el, 'selectedOptions', { get: () => el.options.filter(o => o.selected) });
                Object.defineProperty(el, 'value', {
                  get: () => el.selectedOptions[0]?.value ?? explicitVal,
                  set: v => {
                    explicitVal = String(v);
                    for (const o of el.options) o.selected = o.value === explicitVal;
                  },
                });
              } else {
                el.value = init.value ?? '';
              }
              return el;
            }

            function matchesSingle(el, s) {
              s = s.trim();
              if (s === 'select') return el.tagName === 'SELECT';
              if (s === 'select[data-searchable]') return el.tagName === 'SELECT' && 'searchable' in el.dataset;
              if (s === 'select[data-filter-multiple]') return el.tagName === 'SELECT' && 'filterMultiple' in el.dataset;
              if (s === 'select[data-follows]') return el.tagName === 'SELECT' && 'follows' in el.dataset;
              if (s === 'select[data-option-warnings]') return el.tagName === 'SELECT' && 'optionWarnings' in el.dataset;
              if (s === '[data-field-name]') return 'fieldName' in el.dataset;
              if (s === '.gov-select-wrap') return el.classList.contains('gov-select-wrap');
              if (s === '[data-searchable-search]') return 'searchableSearch' in el.dataset;
              if (s === '[data-searchable-query]') return 'searchableQuery' in el.dataset;
              if (s === '[data-searchable-origin]') return 'searchableOrigin' in el.dataset;
              if (s === '[data-searchable-empty]') return 'searchableEmpty' in el.dataset;
              if (s === '[data-native-select-hint]') return 'nativeSelectHint' in el.dataset;
              if (s === '[data-form-sections-nav]') return 'formSectionsNav' in el.dataset;
              if (s === 'option[value=""]') return el.tagName === 'OPTION' && el.value === '';
              return false;
            }
            function matchesSelector(el, sel) {
              return sel.split(',').some(part => matchesSingle(el, part));
            }
            function queryAll(root, sel) {
              const out = [];
              const walk = n => {
                for (const c of n.children || []) {
                  if (matchesSelector(c, sel)) out.push(c);
                  walk(c);
                }
              };
              walk(root);
              return out;
            }

            const docBody = makeEl('div');
            // F-09: Standalone #finding-controls and #task-bulk-assignee without .gov-select-wrap or [data-field-name]
            const findingControls = makeEl('select', {
              id: 'finding-controls',
              name: 'controls',
              multiple: true,
              dataset: { searchable: 'true' },
              labels: [{ textContent: 'Related controls' }],
            });
            findingControls.append(makeEl('option', { value: 'c1', textContent: 'GOV-01', selected: true }));

            const bulkAssignee = makeEl('select', {
              id: 'task-bulk-assignee',
              name: 'assignee',
              dataset: { searchable: 'true' },
              labels: [{ textContent: 'Responsible' }],
            });
            bulkAssignee.append(makeEl('option', { value: '', textContent: 'Select' }), makeEl('option', { value: 'u1', textContent: 'Ana' }));
            docBody.append(findingControls, bulkAssignee);

            // F-04: Cascading leader (#id_unit) + follower (#id_owner[data-follows="unit"])
            const form = makeEl('form');
            const leader = makeEl('select', { id: 'id_unit', name: 'unit', form });
            leader.append(
              makeEl('option', { value: '', textContent: '---' }),
              makeEl('option', { value: 'unit-a', textContent: 'Unit A', selected: true }),
              makeEl('option', { value: 'unit-b', textContent: 'Unit B' }),
            );
            const follower = makeEl('select', {
              id: 'id_owner',
              name: 'owner',
              form,
              dataset: { searchable: 'true', follows: 'unit' },
              labels: [{ textContent: 'Owner' }],
            });
            follower.append(
              makeEl('option', { value: '', textContent: '---' }),
              makeEl('option', { value: 'alice', textContent: 'Alice', dataset: { units: 'unit-a' }, selected: true }),
              makeEl('option', { value: 'bob', textContent: 'Bob', dataset: { unit: 'unit-b' } }),
              makeEl('option', { value: 'shared', textContent: 'Shared', dataset: { scope: 'unit-a unit-b' } }),
              makeEl('option', { value: 'inactive', textContent: 'Inactive', dataset: { units: 'unit-b' }, disabled: true }),
            );
            const reqFollower = makeEl('select', {
              id: 'id_req_owner',
              name: 'req_owner',
              form,
              required: true,
              dataset: { searchable: 'true', follows: 'unit' },
              labels: [{ textContent: 'Required Owner' }],
            });
            reqFollower.append(
              makeEl('option', { value: '', textContent: '---' }),
              makeEl('option', { value: 'alice', textContent: 'Alice', dataset: { units: 'unit-a' } }),
              makeEl('option', { value: 'bob', textContent: 'Bob', dataset: { unit: 'unit-b' } }),
            );
            form.elements = { unit: leader, owner: follower, req_owner: reqFollower };
            form.append(leader, follower, reqFollower);
            docBody.append(form);

            (async () => {
              const searchableBundle = (await esbuild.build({
                entryPoints: ['frontend/searchable-select.js'],
                bundle: true,
                write: false,
                format: 'iife',
                plugins: [tomPlugin],
              })).outputFiles[0].text;

              const ctx = {
                __makeEl: makeEl,
                gettext: s => s,
                MutationObserver: class { observe() {} },
                HTMLSelectElement: function() {},
                setTimeout,
                queueMicrotask,
                location: { hash: '' },
                window: { addEventListener() {} },
                document: {
                  createElement: tag => makeEl(tag),
                  querySelectorAll: sel => queryAll(docBody, sel),
                  addEventListener() {},
                },
              };
              vm.runInNewContext(searchableBundle, ctx);
              vm.runInNewContext(formSectionsSource, ctx);

              // Verify F-09 standalone wrapping and TomSelect initialization:
              assert.ok(findingControls.tomselect, '#finding-controls should initialize TomSelect');
              assert.ok(findingControls.closest('.gov-select-wrap'), '#finding-controls should be wrapped in .gov-select-wrap');
              assert.ok(bulkAssignee.tomselect, '#task-bulk-assignee should initialize TomSelect');
              assert.ok(bulkAssignee.closest('.gov-select-wrap'), '#task-bulk-assignee should be wrapped in .gov-select-wrap');

              // Verify F-04 initial filtering for unit-a + preserved metadata:
              const ts = follower.tomselect;
              assert.ok(ts);
              assert.deepEqual(Object.keys(ts.options).sort(), ['', 'alice', 'shared']);
              assert.equal(ts.options.alice.units, 'unit-a');
              assert.equal(ts.options.shared.scope, 'unit-a unit-b');
              assert.equal(ts.getValue(), 'alice');

              // Change leader to unit-b: 'alice' must be cleared, options updated to ['', 'bob', 'shared'] (excluding disabled 'inactive').
              const initialOptionCount = follower.options.length;
              leader.value = 'unit-b';
              leader.dispatchEvent({ type: 'change' });
              assert.equal(ts.getValue(), '');
              assert.equal(follower.value, '');
              assert.deepEqual(Object.keys(ts.options).sort(), ['', 'bob', 'shared']);
              assert.equal(ts.options.bob.unit, 'unit-b');
              assert.ok(!('inactive' in ts.options));

              // User selects 'bob' interactively (non-silent): must retain value and not synthesize duplicate <option>s.
              ts.setValue('bob', false);
              assert.equal(ts.getValue(), 'bob');
              assert.equal(follower.value, 'bob');
              assert.equal(follower.options.length, initialOptionCount);

              // Required follower select must not expose blank '' option in TomSelect dropdown.
              assert.deepEqual(Object.keys(reqFollower.tomselect.options).sort(), ['bob']);
              console.log('OK');
            })().catch(err => { console.error(err); process.exit(1); });
            """
        )
    )
    assert output == "OK"
    from core.translation_catalog import javascript_message_keys

    javascript_message_keys.cache_clear()
    keys = javascript_message_keys()
    assert "The previous selection is no longer eligible. Choose a person from the updated list." in keys
    assert "Remove" in keys


@pytest.mark.django_db
def test_f05_planning_copy_controls_keeps_checkbox_outside_summary():
    request = RequestFactory().get("/manage/planning/controls/")
    request.resolver_match = resolve("/manage/")
    request.user = AnonymousUser()
    control = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000099",
        code="GOV-01",
        title="Cybersecurity Governance",
        description="Maintain documented governance roles.",
    )
    form = SimpleNamespace(
        non_field_errors="",
        controls=SimpleNamespace(errors=""),
        rationale=SimpleNamespace(id_for_label="id_rationale", label="Rationale", errors=""),
    )
    html = render_to_string(
        "management/planning_copy_controls.html",
        {
            "request": request,
            "csrf_token": "tok",
            "revision": SimpleNamespace(
                pk="00000000-0000-0000-0000-000000000010",
                revision=1,
                plan=SimpleNamespace(code="PDTIC-2026"),
            ),
            "baseline": SimpleNamespace(
                pk="00000000-0000-0000-0000-000000000011",
                program="ISO 27001",
                release=SimpleNamespace(version="2026.1"),
            ),
            "domains": [],
            "page": Paginator([control], 20).page(1),
            "form": form,
        },
    )
    summaries = re.findall(r"<summary\b[^>]*>(.*?)</summary>", html, flags=re.IGNORECASE | re.DOTALL)
    assert summaries, "Expected at least one <summary> element"
    for summary_inner in summaries:
        assert "<input" not in summary_inner.lower()
        assert "<label" not in summary_inner.lower()
    assert f'name="controls" value="{control.pk}"' in html


def test_f06_work_boards_and_project_workspace_reinitialize_gov_action_ui():
    work_boards_js = (REPO_ROOT / "static/js/work-boards.js").read_text(encoding="utf-8")
    workspace_js = (REPO_ROOT / "static/js/project-workspace.js").read_text(encoding="utf-8")
    assert "window.GovActionUI?.dispose(metrics);" in work_boards_js
    assert "window.GovActionUI?.initialize(updatedMetrics);" in work_boards_js
    assert "window.GovActionUI?.dispose(root);" in work_boards_js
    assert "window.GovActionUI?.initialize(root);" in work_boards_js

    assert "window.GovActionUI?.dispose(board);" in workspace_js
    assert "window.GovActionUI?.initialize(board);" in workspace_js
    assert "window.GovActionUI?.dispose(current);" in workspace_js
    assert "window.GovActionUI?.initialize(updated);" in workspace_js
    assert "window.GovActionUI?.initialize(card);" in workspace_js

    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');

            const source = fs.readFileSync('static/js/work-boards.js', 'utf8');
            const calls = [];
            const makeBoardNode = (name, dataset = {}) => {
              const listeners = {};
              return {
                name,
                dataset: { ...dataset },
                hidden: false,
                classList: { toggle() {}, remove() {}, add() {}, contains() { return false; } },
                setAttribute() {},
                removeAttribute() {},
                querySelector(sel) {
                  if (sel === '[data-work-announcement]') return { classList: { toggle() {} }, scrollIntoView() {}, textContent: '' };
                  if (sel === '.project-board') return {};
                  return null;
                },
                querySelectorAll() { return []; },
                addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
                trigger(t, ev) { return Promise.all((listeners[t] || []).map(fn => fn(ev))); },
                replaceWith(next) { calls.push(`replace:${name}->${next.name}`); },
              };
            };

            const initialRoot = makeBoardNode('old-root', { workBoard: 'tasks' });
            const initialMetrics = makeBoardNode('old-metrics');
            const nextRoot = makeBoardNode('new-root', { workBoard: 'tasks' });
            const nextMetrics = makeBoardNode('new-metrics');

            (async () => {
              const ctx = {
                gettext: s => s,
                localStorage: { getItem: () => '[]', setItem() {} },
                history: { replaceState() {} },
                GovKanban: { scrollState: () => ({}), restoreScroll() {}, moveCard() {}, edgeScroll() {} },
                DOMParser: class {
                  parseFromString() {
                    return {
                      querySelector(sel) {
                        if (sel === '[data-work-board]') return nextRoot;
                        if (sel === '[data-work-metrics]') return nextMetrics;
                        return null;
                      },
                    };
                  }
                },
                fetch: async () => ({ ok: true, redirected: false, text: async () => '<html></html>' }),
                document: {
                  querySelector(sel) {
                    if (sel === '[data-work-board]') return initialRoot;
                    if (sel === '[data-work-metrics]') return initialMetrics;
                    return null;
                  },
                },
                window: {
                  location: { href: 'http://gov.test/board' },
                  GovActionUI: {
                    dispose: el => calls.push(`dispose:${el.name}`),
                    initialize: el => calls.push(`init:${el.name}`),
                  },
                },
              };
              vm.runInNewContext(source, ctx);
              const refreshLink = { href: 'http://gov.test/board?page=2' };
              await initialRoot.trigger('click', {
                preventDefault() {},
                target: { closest: sel => (sel.includes('[data-work-refresh]') ? refreshLink : null) },
              });
              assert.deepEqual(calls, [
                'dispose:old-metrics',
                'replace:old-metrics->new-metrics',
                'init:new-metrics',
                'dispose:old-root',
                'replace:old-root->new-root',
                'init:new-root',
              ]);
              console.log('OK');
            })().catch(err => { console.error(err); process.exit(1); });
            """
        )
    )
    assert output == "OK"


@pytest.mark.django_db
def test_f07_and_f08_session_lifetime_skips_client_only_forms_and_clears_palette_recents():
    gantt_js = (REPO_ROOT / "static/js/gantt-editor.js").read_text(encoding="utf-8")
    assert gantt_js.count('"data-client-only": "true"') == 2

    class _TotpDummyForm(forms.Form):
        totp = forms.CharField()

    request = RequestFactory().get("/accounts/totp/setup/")
    request.user = SimpleNamespace(get_username=lambda: "admin", is_authenticated=True)
    totp_html = render_to_string(
        "registration/totp_setup.html",
        {
            "request": request,
            "csrf_token": "tok",
            "grouped_secret": "ABCD EFGH",
            "form": _TotpDummyForm(),
        },
    )
    assert "data-logout-form" in totp_html

    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');

            const sessionSource = fs.readFileSync('static/js/session-lifetime.js', 'utf8');
            const paletteSource = fs.readFileSync('static/js/command-palette.js', 'utf8');
            const appSource = fs.readFileSync('static/js/app.js', 'utf8');

            const makeStorage = initial => {
              const store = { ...initial };
              return new Proxy(store, {
                get(target, prop) {
                  if (prop === 'getItem') return k => (k in target ? target[k] : null);
                  if (prop === 'setItem') return (k, v) => { target[k] = String(v); };
                  if (prop === 'removeItem') return k => { delete target[k]; };
                  return target[prop];
                },
              });
            };

            (async () => {
              // 1. Test session-lifetime.js: skips [data-client-only] forms & clears govtic-palette-recent* on 401/mismatch
              const storage = makeStorage({
                'govtic-palette-recent-v2:user-1': '[{"label":"Secret"}]',
                'govtic-palette-recent': 'legacy',
                'govtic-sidebar': 'collapsed',
              });
              const docListeners = {};
              const slots = {};
              const getSlot = name => (slots[name] ||= {
                hidden: true,
                disabled: false,
                href: 'http://gov.test/accounts/login/',
                setAttribute() {},
                removeAttribute() {},
                addEventListener() {},
                getClientRects: () => [{ width: 10 }],
                focus() {},
              });
              let fetchResponse = {
                ok: true,
                status: 200,
                redirected: false,
                json: async () => ({ user: 'user-1', idle: 600, absolute: 3600, csrf: 'tok2' }),
              };
              const sessionDialog = {
                open: false,
                showModal() { this.open = true; },
                close() { this.open = false; },
                contains: () => false,
                addEventListener() {},
                querySelector: sel => {
                  const m = /\\[data-session-([^\\]]+)\\]/.exec(sel);
                  return m ? getSlot(m[1]) : null;
                },
              };
              const ctx = {
                Date,
                Math,
                JSON,
                URL,
                WeakSet,
                AbortSignal: { timeout: () => ({}) },
                setInterval: () => 1,
                fetch: async () => fetchResponse,
                location: { href: 'http://gov.test/manage/' },
                window: {
                  localStorage: storage,
                  addEventListener() {},
                  // app.js (loaded first on every page) provides this; its own behavior is checked below.
                  govticClearPaletteRecents() {
                    Object.keys(storage)
                      .filter(key => key.startsWith('govtic-palette-recent'))
                      .forEach(key => storage.removeItem(key));
                  },
                },
                document: {
                  hidden: false,
                  body: {},
                  activeElement: null,
                  getElementById(id) {
                    if (id === 'session-lifetime') {
                      return { textContent: JSON.stringify({ url: '/session/', user: 'user-1', idle: 600, absolute: 3600, warning: 60 }) };
                    }
                    if (id === 'session-dialog') return sessionDialog;
                    return null;
                  },
                  querySelector: () => ({ value: 'csrf1' }),
                  querySelectorAll: () => [],
                  addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
                },
              };
              vm.runInNewContext(sessionSource, ctx);
              await new Promise(r => setTimeout(r, 10));

              const submitHandler = docListeners.submit[0];
              // Client-only form must NOT be preventDefault-ed:
              let clientPrevented = false;
              await submitHandler({
                target: { method: 'post', matches: sel => sel === '[data-client-only]' },
                preventDefault() { clientPrevented = true; },
                stopImmediatePropagation() {},
              });
              assert.equal(clientPrevented, false);

              // Server form IS intercepted by session check:
              let serverPrevented = false;
              let resubmitted = false;
              const serverForm = {
                method: 'post',
                matches: () => false,
                requestSubmit() { resubmitted = true; },
              };
              await submitHandler({
                target: serverForm,
                preventDefault() { serverPrevented = true; },
                stopImmediatePropagation() {},
              });
              assert.equal(serverPrevented, true);
              assert.equal(resubmitted, true);

              // Trigger 401 session expiry -> govtic-palette-recent* cleared, govtic-sidebar preserved!
              fetchResponse = { ok: false, status: 401, redirected: false };
              await submitHandler({
                target: { method: 'post', matches: () => false, requestSubmit() {} },
                preventDefault() {},
                stopImmediatePropagation() {},
              });
              assert.equal(storage.getItem('govtic-palette-recent-v2:user-1'), null);
              assert.equal(storage.getItem('govtic-palette-recent'), null);
              assert.equal(storage.getItem('govtic-sidebar'), 'collapsed');

              // 2. Test app.js clears govtic-palette-recent* on any form[data-logout-form] submit
              const appStorage = makeStorage({
                'govtic-palette-recent-v2:user-1': '[{"label":"Confidential"}]',
                'govtic-sidebar': 'collapsed',
              });
              const appDocListeners = {};
              const appCtx = {
                window: {
                  localStorage: appStorage,
                  sessionStorage: makeStorage({}),
                  matchMedia: () => ({ matches: false, addEventListener() {} }),
                  addEventListener() {},
                  location: { pathname: '/accounts/totp/setup/', href: 'http://gov.test/accounts/totp/setup/' },
                },
                sessionStorage: makeStorage({}),
                localStorage: appStorage,
                location: { hash: '', pathname: '/accounts/totp/setup/', href: 'http://gov.test/accounts/totp/setup/' },
                matchMedia: () => ({ matches: false, addEventListener() {} }),
                ResizeObserver: class { observe() {} },
                requestAnimationFrame: () => 1,
                setTimeout: () => 1,
                clearTimeout() {},
                gettext: s => s,
                ngettext: s => s,
                interpolate: s => s,
                URL,
                URLSearchParams,
                Event: class {},
                document: {
                  documentElement: { dataset: {}, style: { setProperty() {} } },
                  body: { dataset: {}, classList: { toggle() {} }, append() {}, addEventListener() {} },
                  activeElement: null,
                  createElement: () => ({ className: '', setAttribute() {}, append() {}, addEventListener() {} }),
                  createElementNS: () => ({ setAttribute() {}, append() {} }),
                  getElementById: () => null,
                  querySelector: () => null,
                  querySelectorAll: () => [],
                  addEventListener(type, fn) { (appDocListeners[type] ||= []).push(fn); },
                },
              };
              vm.runInNewContext(appSource, appCtx);
              for (const fn of (appDocListeners.submit || [])) {
                fn({
                  defaultPrevented: false,
                  target: {
                    dataset: {},
                    matches: sel => sel === 'form[data-logout-form]',
                    getAttribute: k => (k === 'method' ? 'post' : null),
                    hasAttribute: () => false,
                  },
                  preventDefault() {},
                });
              }
              assert.equal(appStorage.getItem('govtic-palette-recent-v2:user-1'), null);
              assert.equal(appStorage.getItem('govtic-sidebar'), 'collapsed');

              // 3. Test command-palette.js prunes foreign user keys on load
              const paletteStorage = makeStorage({
                'govtic-palette-recent-v2:user-a': '[{"label":"User A Record"}]',
                'govtic-palette-recent-v2:user-b': '[{"label":"User B Record","url":"/manage/tasks/"}]',
              });
              const makeSimpleEl = (extra = {}) => ({
                value: '',
                textContent: '',
                dataset: {},
                children: [],
                classList: { add() {}, remove() {}, toggle() {} },
                scrollIntoView() {},
                replaceChildren() {},
                append() {},
                setAttribute() {},
                removeAttribute() {},
                addEventListener() {},
                querySelector: () => null,
                querySelectorAll: () => [],
                ...extra,
              });
              const paletteCtx = {
                URL,
                URLSearchParams,
                AbortController,
                Date,
                gettext: s => s,
                ngettext: s => s,
                interpolate: s => s,
                navigator: { platform: 'Linux', userAgent: 'Linux' },
                window: {
                  localStorage: paletteStorage,
                  location: { origin: 'http://gov.test', pathname: '/manage/', search: '', href: 'http://gov.test/manage/' },
                  clearTimeout() {},
                  setTimeout: () => 1,
                  govticDialog: { open() {}, close() {} },
                },
                document: {
                  documentElement: { dataset: {} },
                  getElementById(id) {
                    if (id === 'command-palette') return makeSimpleEl({ dataset: { userKey: 'user-b' } });
                    if (id === 'command-palette-input') return makeSimpleEl();
                    if (id === 'command-palette-results') return makeSimpleEl();
                    if (id === 'command-palette-status') return makeSimpleEl();
                    if (id === 'command-palette-entries') return { textContent: JSON.stringify([{ label: 'Tasks', url: '/manage/tasks/' }]) };
                    if (id === 'command-palette-actions') return { textContent: '[]' };
                    return null;
                  },
                  querySelector: () => null,
                  querySelectorAll: () => [],
                  createElement: () => makeSimpleEl({ classList: { add() {} } }),
                  createElementNS: () => makeSimpleEl(),
                  addEventListener() {},
                },
              };
              vm.runInNewContext(paletteSource, paletteCtx);
              assert.equal(paletteStorage.getItem('govtic-palette-recent-v2:user-a'), null);
              assert.ok(paletteStorage.getItem('govtic-palette-recent-v2:user-b'));
              console.log('OK');
            })().catch(err => { console.error(err); process.exit(1); });
            """
        )
    )
    assert output == "OK"


@pytest.mark.django_db
def test_f10_admin_login_keeps_literal_login_body_class_in_spanish(client):
    admin_login_template = (REPO_ROOT / "templates/admin/login.html").read_text(encoding="utf-8")
    assert len(re.findall(r"{%\s*load\b[^%]*\bi18n\b", admin_login_template)) == 1
    assert '{% translate "login" %}' not in admin_login_template

    with translation.override("es"):
        response = client.get(reverse("admin:login"))
    assert response.status_code == 200
    html = response.content.decode()
    body_match = re.search(r'<body[^>]*class="([^"]*)"', html)
    assert body_match is not None
    classes = body_match.group(1).split()
    assert "login" in classes
    assert "inicio" not in classes


def test_f11_ppm_gantt_collapse_all_and_empty_dependency_cleanup():
    ppm_js = (REPO_ROOT / "static/js/ppm-gantt.js").read_text(encoding="utf-8")
    assert 'gettext("No dates")' not in ppm_js

    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');

            const source = fs.readFileSync('static/js/ppm-gantt.js', 'utf8');

            function makeContainer(id = '') {
              const el = {
                id,
                value: '',
                textContent: '',
                dataset: { ppmState: 'test' },
                children: [],
                parentElement: null,
                style: { setProperty() {} },
                setAttribute(k, v) { el[k] = v; },
                append(...nodes) {
                  for (const n of nodes) {
                    if (typeof n === 'object' && n) n.parentElement = el;
                    el.children.push(n);
                  }
                },
                replaceChildren() { el.children = []; },
                remove() {
                  if (el.parentElement) {
                    el.parentElement.children = el.parentElement.children.filter(c => c !== el);
                  }
                },
                closest(sel) { return sel === '.project-timeline' ? timelineWrapper : null; },
                querySelector(sel) {
                  if (sel === '.gantt-container') return makeContainer('gantt-container');
                  return null;
                },
                querySelectorAll(sel) {
                  const found = [];
                  const walk = n => {
                    for (const c of n.children || []) {
                      if (typeof c !== 'object' || !c) continue;
                      if (sel === '[data-ppm-parent]' && c.dataset?.ppmParent) found.push(c);
                      if (sel === '[data-gantt-dependency-list="saved"]' && c.dataset?.ganttDependencyList === 'saved') found.push(c);
                      if (sel === '.gantt-dependency-target' && c.className === 'gantt-dependency-target') found.push(c);
                      walk(c);
                    }
                  };
                  walk(el);
                  return found;
                },
              };
              return el;
            }

            const rows = [
              // Unscheduled parent with a scheduled child:
              { key: 'program:unsched', name: 'Unscheduled Program', kind: 'program', parent: null, start: null, end: null, url: '/p1' },
              { key: 'project:child1', name: 'Scheduled Child of Unscheduled', kind: 'project', parent: 'program:unsched', start: '2026-01-01', end: '2026-04-01', progress: 20, url: '/c1' },
              // Scheduled parent with a scheduled child:
              { key: 'program:sched', name: 'Scheduled Program', kind: 'program', parent: null, start: '2026-01-01', end: '2026-12-01', progress: 50, url: '/p2' },
              { key: 'project:child2', name: 'Scheduled Child of Scheduled', kind: 'project', parent: 'program:sched', start: '2026-02-01', end: '2026-06-01', progress: 10, url: '/c2' },
            ];

            let timelineWrapper = makeContainer('timeline');
            const tree = makeContainer('ppm-tree');
            const host = makeContainer('ppm-gantt');
            const staleDeps = makeContainer('stale-deps');
            staleDeps.dataset.ganttDependencyList = 'saved';
            timelineWrapper.append(tree, host, staleDeps);
            const unscheduled = makeContainer('ppm-unscheduled');
            const scale = makeContainer('ppm-scale');
            const status = makeContainer('ppm-gantt-status');
            const expandBtn = makeContainer('ppm-expand');
            const collapseBtn = makeContainer('ppm-collapse');

            const elementsById = {
              'ppm-gantt-data': { textContent: JSON.stringify(rows) },
              'ppm-relations-data': { textContent: '[]' },
              'ppm-tree': tree,
              'ppm-gantt': host,
              'ppm-unscheduled': unscheduled,
              'ppm-scale': scale,
              'ppm-gantt-status': status,
              'ppm-expand': expandBtn,
              'ppm-collapse': collapseBtn,
            };

            let savedSession = {};
            const makeCtx = () => ({
              Date,
              Math,
              Map,
              Set,
              JSON,
              gettext: s => s,
              interpolate: (tmpl, vals) => tmpl.replace(/%\\(([^)]+)\\)s/g, (_, k) => vals[k]),
              sessionStorage: {
                getItem: k => savedSession[k] || null,
                setItem: (k, v) => { savedSession[k] = v; },
              },
              Gantt: class { constructor() {} },
              window: {
                govticLocale: { language: 'en-us' },
                GanttDependencies: { render() {} },
              },
              document: {
                getElementById: id => elementsById[id] || null,
                createElement: () => makeContainer(),
                createTextNode: text => text,
              },
            });

            vm.runInNewContext(source, makeCtx());
            assert.equal(tree.children.length, 3);

            // Collapse all: only 'program:sched' is in #ppm-tree ([data-ppm-parent]); 'program:unsched' must NOT be collapsed!
            collapseBtn.onclick();
            const renderedNames = tree.children.map(el => el.children.find(c => c.href)?.textContent);
            assert.deepEqual(renderedNames, ['Scheduled Child of Unscheduled', 'Scheduled Program']);

            // Empty scheduled tasks: stale [data-gantt-dependency-list="saved"] must be removed!
            elementsById['ppm-gantt-data'] = {
              textContent: JSON.stringify([
                { key: 'program:unsched', name: 'Only Unscheduled', kind: 'program', parent: null, start: null, end: null, url: '/p1' },
              ]),
            };
            assert.equal(timelineWrapper.querySelectorAll('[data-gantt-dependency-list="saved"]').length, 1);
            vm.runInNewContext(source, makeCtx());
            assert.equal(timelineWrapper.querySelectorAll('[data-gantt-dependency-list="saved"]').length, 0);
            console.log('OK');
            """
        )
    )
    assert output == "OK"


@pytest.mark.django_db
def test_g19_planning_cycle_detail_gates_profile_link_on_capability_not_is_superuser(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    profile_url = reverse("management:planning-profile", args=[cycle.template_id])
    detail_url = reverse("management:planning-cycle-detail", args=[cycle.pk])

    # Non-admin planning manager must NOT see the Evidence requirements profile link.
    client.force_login(manager)
    manager_html = client.get(detail_url).content.decode()
    assert profile_url not in manager_html

    # Assigning Role.ADMIN (without is_superuser!) exposes governance configuration capabilities and shows the link.
    RoleAssignment.objects.create(user=manager, role_id=Role.ADMIN, unit=None)
    admin_html = client.get(detail_url).content.decode()
    assert not manager.is_superuser
    assert profile_url in admin_html

    # Direct template capability gate check for global_capabilities (matching unit_id="" in profile view):
    template_source = (REPO_ROOT / "templates/management/planning_cycle_detail.html").read_text(
        encoding="utf-8"
    )
    assert "request.user.is_superuser" not in template_source
    assert " in capabilities" not in template_source
    assert "'settings.governance.update' in global_capabilities" in template_source


@pytest.mark.django_db
def test_w09_finding_detail_hides_discussion_mutation_controls_when_program_archived(client, finding_case):
    from work.models import DiscussedRecord, RecordComment

    finding, compliance_manager, _reviewer = finding_case
    RecordComment.objects.create(
        kind=DiscussedRecord.FINDING,
        record_id=finding.pk,
        author=compliance_manager,
        body="Historical audit note preserved after archiving.",
    )
    detail_url = reverse("compliance:finding-detail", args=[finding.pk])
    comment_url = reverse("compliance:finding-comment", args=[finding.pk])
    follow_url = reverse("compliance:finding-follow", args=[finding.pk])

    client.force_login(compliance_manager)
    active_html = client.get(detail_url).content.decode()
    assert comment_url in active_html
    assert follow_url in active_html
    assert "Historical audit note preserved after archiving." in active_html

    program = finding.program
    program.status = "ARCHIVED"
    program.save(update_fields=["status"])

    archived_html = client.get(detail_url).content.decode()
    assert comment_url not in archived_html
    assert follow_url not in archived_html
    assert 'id="discussion"' in archived_html
    assert "Historical audit note preserved after archiving." in archived_html
