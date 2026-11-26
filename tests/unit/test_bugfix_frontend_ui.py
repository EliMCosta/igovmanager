from __future__ import annotations

import shutil
import subprocess
import textwrap
from types import SimpleNamespace

import pytest
from django.template.loader import render_to_string

from tests.support.paths import REPO_ROOT


def _run_node(script: str) -> str:
    if shutil.which("node") is None:
        pytest.skip("Node.js runtime not installed in test environment.")
    result = subprocess.run(
        ["node", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, f"Node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    return result.stdout.strip()


def test_publication_preview_preserves_zero_rto_rpo_and_avoids_dash_percent():
    publication = SimpleNamespace(
        resource_type="SERVICE",
        get_resource_type_display="Service",
    )
    html_zero_and_none = render_to_string(
        "management/_publication_preview.html",
        {
            "publication": publication,
            "preview_title": "Core Directory",
            "preview_payload": {
                "service_type": "TECHNICAL",
                "description": "Identity directory",
                "audience": "All units",
                "service_hours": "24x7",
                "availability_target": None,
                "rto_hours": 0,
                "rpo_hours": 0,
                "criticality": "CRITICAL",
                "request_instructions": "",
            },
        },
    )
    assert "—%" not in html_zero_and_none
    assert "<dd>—</dd>" in html_zero_and_none
    assert "<dd>0 h/ 0 h</dd>" in html_zero_and_none

    html_zero_avail = render_to_string(
        "management/_publication_preview.html",
        {
            "publication": publication,
            "preview_title": "Zero Avail",
            "preview_payload": {
                "service_type": "TECHNICAL",
                "description": "Test",
                "audience": "",
                "service_hours": "",
                "availability_target": 0,
                "rto_hours": None,
                "rpo_hours": None,
                "criticality": "LOW",
                "request_instructions": "",
            },
        },
    )
    assert "<dd>0%</dd>" in html_zero_avail
    assert "<dd>— h/ — h</dd>" in html_zero_avail


def test_publication_diff_preserves_zero_and_false_while_dashing_empty_values():
    html = render_to_string(
        "management/_publication_diff.html",
        {
            "before_label": "Published",
            "after_label": "Draft",
            "rows": [
                {"field": "RTO (hours)", "before": 4, "after": 0},
                {"field": "RPO (hours)", "before": 0, "after": 2},
                {"field": "File attached", "before": False, "after": True},
                {"field": "Linked services", "before": [], "after": "Mail"},
                {"field": "Notes", "before": None, "after": ""},
            ],
        },
    )
    assert "<th>" not in html  # uses <th scope="col|row">
    assert '<th scope="row">RTO (hours)</th>\n        <td>4</td>\n        <td>0</td>' in html
    assert '<th scope="row">RPO (hours)</th>\n        <td>0</td>\n        <td>2</td>' in html
    assert '<th scope="row">File attached</th>\n        <td>False</td>\n        <td>True</td>' in html
    assert '<th scope="row">Linked services</th>\n        <td>—</td>\n        <td>Mail</td>' in html
    assert '<th scope="row">Notes</th>\n        <td>—</td>\n        <td>—</td>' in html


def test_closed_confirmation_dialogs_do_not_bypass_submit_guards_in_js():
    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');

            function makeSubmitEvent(submitter) {
              return {
                submitter,
                defaultPrevented: false,
                preventDefault() { this.defaultPrevented = true; },
              };
            }

            // 1. static/js/form-sections.js
            {
              const listeners = {};
              let modalOpened = 0;
              const content = { replaceChildren() {} };
              const dialog = {
                open: false,
                querySelector: sel => (sel === '[data-form-review-content]' ? content : null),
                showModal() { this.open = true; modalOpened += 1; },
              };
              const sectionTitle = { textContent: 'General' };
              const badge = { textContent: '', hidden: true };
              const link = {
                hash: '#sec-1',
                querySelector: sel => (sel === '[data-form-section-title]' ? sectionTitle : badge),
                setAttribute() {},
                removeAttribute() {},
                addEventListener() {},
              };
              const section = {
                id: 'sec-1',
                tagName: 'SECTION',
                hidden: false,
                closest: sel => (sel === '.form-section' ? section : null),
                contains: node => node === section,
                querySelector: () => null,
                querySelectorAll: () => [],
              };
              const form = {
                hasAttribute: attr => attr === 'data-review-form-progress',
                addEventListener: (evt, cb) => { (listeners[evt] ||= []).push(cb); },
                querySelector: sel => (sel === '#form-review-dialog' ? dialog : null),
                querySelectorAll: () => [],
              };
              const layout = {
                dataset: {},
                contains: node => node === section,
                closest: sel => (sel === 'form' ? form : null),
              };
              const nav = {
                dataset: {},
                closest: sel => (sel === '.form-sections-layout' ? layout : null),
                querySelectorAll: sel => (sel === 'a[href^="#"]' ? [link] : []),
              };
              const documentStub = {
                readyState: 'complete',
                addEventListener() {},
                querySelectorAll: sel => (sel === '[data-form-sections-nav]' ? [nav] : []),
                getElementById: id => (id === 'sec-1' ? section : null),
                createElement: () => ({ className: '', textContent: '', append() {} }),
              };
              const ctx = vm.createContext({
                document: documentStub,
                window: { addEventListener() {}, location: { hash: '' } },
                location: { hash: '' },
                HTMLSelectElement: class {},
                gettext: s => s,
                ngettext: (s, p, n) => (n === 1 ? s : p),
                interpolate: (fmt, args) => fmt,
              });
              vm.runInContext(fs.readFileSync('static/js/form-sections.js', 'utf8'), ctx);
              const confirmBtn = { hasAttribute: attr => attr === 'data-form-confirm-save' };

              // Implicit Enter submit while dialog is closed must open review modal instead of bypassing.
              const closedEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(closedEvt));
              assert.equal(closedEvt.defaultPrevented, true);
              assert.equal(modalOpened, 1);
              assert.equal(dialog.open, true);

              // Clicking Confirm inside the open dialog allows submission.
              const openEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(openEvt));
              assert.equal(openEvt.defaultPrevented, false);
            }

            // 2. static/js/module-settings.js
            {
              const listeners = {};
              let modalOpened = 0;
              const confirmCount = { textContent: '' };
              const dialog = {
                open: false,
                querySelector: () => confirmCount,
                showModal() { this.open = true; modalOpened += 1; },
              };
              const summary = { textContent: '', dataset: { summary: '%(enabled)s, %(disabled)s' } };
              const input = {
                name: 'modules',
                value: 'finance',
                checked: false,
                disabled: false,
                indeterminate: false,
                dataset: { moduleKey: 'finance', moduleAncestors: '', saved: 'true' },
                labels: [{ textContent: 'Finance' }],
                parentElement: { querySelector: () => null },
                after() {},
              };
              const dummyList = { replaceChildren() {} };
              const dummyWrap = { hidden: false };
              const enableAll = { hidden: true, addEventListener() {} };
              const form = {
                hasAttribute: () => false,
                addEventListener: (evt, cb) => { (listeners[evt] ||= []).push(cb); },
                querySelectorAll: sel => (sel === '[data-module-key]' ? [input] : []),
                querySelector: sel => {
                  const map = {
                    '[data-module-count]': summary,
                    '[data-module-enabled]': dummyList,
                    '[data-module-disabled]': dummyList,
                    '[data-module-enabled-wrap]': dummyWrap,
                    '[data-module-disabled-wrap]': dummyWrap,
                    '[data-module-list]': dummyWrap,
                    '[data-module-changes]': dummyWrap,
                    '[data-enable-all-modules]': enableAll,
                    '#module-changes-dialog': dialog,
                  };
                  return map[sel] || null;
                },
              };
              const ctx = vm.createContext({
                document: {
                  querySelector: sel => (sel === '[data-module-settings]' ? form : null),
                  createElement: () => ({ textContent: '', disabled: false }),
                },
                window: {},
              });
              vm.runInContext(fs.readFileSync('static/js/module-settings.js', 'utf8'), ctx);
              const confirmBtn = { hasAttribute: attr => attr === 'data-module-confirm' };

              const closedEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(closedEvt));
              assert.equal(closedEvt.defaultPrevented, true);
              assert.equal(modalOpened, 1);

              const openEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(openEvt));
              assert.equal(openEvt.defaultPrevented, false);
            }

            // 3. static/js/compliance-assessment.js
            {
              const listeners = {};
              let modalOpened = 0;
              const dialog = { open: false, showModal() { this.open = true; modalOpened += 1; } };
              const form = {
                addEventListener: (evt, cb) => { (listeners[evt] ||= []).push(cb); },
                querySelector: sel => (sel === '#assessment-resubmit' ? dialog : null),
                querySelectorAll: () => [],
              };
              const ctx = vm.createContext({
                document: {
                  querySelector: sel => (sel === '[data-assessment-revision]' ? form : null),
                  querySelectorAll: () => [],
                },
              });
              vm.runInContext(fs.readFileSync('static/js/compliance-assessment.js', 'utf8'), ctx);
              const confirmBtn = { value: 'submit', hasAttribute: attr => attr === 'data-confirm-resubmit' };

              const closedEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(closedEvt));
              assert.equal(closedEvt.defaultPrevented, true);
              assert.equal(modalOpened, 1);

              const openEvt = makeSubmitEvent(confirmBtn);
              listeners.submit.forEach(fn => fn(openEvt));
              assert.equal(openEvt.defaultPrevented, false);
            }

            console.log('OK');
            """
        )
    )
    assert output == "OK"


def test_browser_enter_submit_and_hidden_searchable_select_behavior():
    if not (REPO_ROOT / "node_modules" / "@playwright" / "test").exists():
        pytest.skip("Playwright not installed in test environment.")
    output = _run_node(
        textwrap.dedent(
            """
            const assert = require('node:assert/strict');
            const { chromium } = require('@playwright/test');

            (async () => {
              const browser = await chromium.launch();
              const page = await browser.newPage();

              // A. Initially hidden searchable select controlled by data-hides-fields + server-disabled control
              await page.setContent(`
                <form>
                  <div data-field-name="scope">
                    <label for="id_scope">Scope</label>
                    <select id="id_scope" name="scope" data-hides-fields="unit locked_unit" data-hides-when="GLOBAL">
                      <option value="UNIT">Specific unit</option>
                      <option value="GLOBAL" selected>Global</option>
                    </select>
                  </div>
                  <div data-field-name="unit">
                    <label for="id_unit">Unit</label>
                    <select id="id_unit" name="unit" data-searchable="true">
                      <option value="">Select unit</option>
                      <option value="1">IT Governance</option>
                      <option value="2">Security</option>
                    </select>
                    <div data-searchable-search data-remove-label="Remove" hidden>
                      <label for="id_unit_search">Search Unit</label>
                      <input type="search" id="id_unit_search" data-searchable-query>
                      <p data-searchable-empty hidden>No matching options</p>
                    </div>
                  </div>
                  <div data-field-name="locked_unit">
                    <label for="id_locked_unit">Locked unit</label>
                    <select id="id_locked_unit" name="locked_unit" data-searchable="true" disabled>
                      <option value="9" selected>Locked Unit</option>
                    </select>
                  </div>
                </form>
              `);
              await page.evaluate(() => { window.gettext = m => m; });
              await page.addScriptTag({ path: 'static/js/app.js' });
              await page.addScriptTag({ path: 'static/js/searchable-select.js' });

              const initial = await page.evaluate(() => ({
                hasTs: Boolean(document.getElementById('id_unit').tomselect),
                tsDisabled: document.getElementById('id_unit').tomselect?.isDisabled,
                lockedDisabled: document.getElementById('id_locked_unit').disabled,
                lockedHasTs: Boolean(document.getElementById('id_locked_unit').tomselect),
              }));
              assert.deepEqual(initial, {
                hasTs: true,
                tsDisabled: true,
                lockedDisabled: true,
                lockedHasTs: false,
              });

              await page.selectOption('#id_scope', 'UNIT');
              await page.locator('#id_unit_search').click();
              await page.locator('#id_unit_search').fill('Sec');
              await page.locator('.ts-dropdown [data-value="2"]').click();

              const afterUnhide = await page.evaluate(() => ({
                tsDisabled: document.getElementById('id_unit').tomselect?.isDisabled,
                lockedStillDisabled: document.getElementById('id_locked_unit').disabled,
                formData: Object.fromEntries(new FormData(document.querySelector('form'))),
              }));
              assert.deepEqual(afterUnhide, {
                tsDisabled: false,
                lockedStillDisabled: true,
                formData: { scope: 'UNIT', unit: '2' },
              });

              // B. Implicit Enter submit in compliance-assessment even when dialog precedes action bar
              await page.setContent(`
                <form data-assessment-revision>
                  <input type="text" id="note" name="note" value="Updated">
                  <dialog id="assessment-resubmit">
                    <button type="submit" name="intent" value="submit" data-confirm-resubmit>Confirm resubmission</button>
                  </dialog>
                  <button type="submit" name="intent" value="submit">Save and submit</button>
                </form>
              `);
              await page.addScriptTag({ path: 'static/js/compliance-assessment.js' });
              await page.evaluate(() => {
                window.__submitted = false;
                document.querySelector('form').addEventListener('submit', e => {
                  if (!e.defaultPrevented) {
                    window.__submitted = true;
                    e.preventDefault();
                  }
                });
              });
              await page.locator('#note').focus();
              await page.keyboard.press('Enter');
              const afterEnter = await page.evaluate(() => ({
                dialogOpen: document.getElementById('assessment-resubmit').open,
                submitted: window.__submitted,
              }));
              assert.deepEqual(afterEnter, { dialogOpen: true, submitted: false });

              await page.locator('[data-confirm-resubmit]').click();
              const afterConfirm = await page.evaluate(() => window.__submitted);
              assert.equal(afterConfirm, true);

              // C. Implicit Enter submit in form-sections.js opens review dialog instead of bypassing
              await page.setContent(`
                <form data-review-form-progress>
                  <div class="form-sections-layout">
                    <nav data-form-sections-nav>
                      <a href="#sec-1"><span data-form-section-title>General</span><small data-form-section-status hidden></small></a>
                    </nav>
                    <section class="form-section" id="sec-1">
                      <label for="id_title">Title</label>
                      <input type="text" id="id_title" name="title" value="Decision 1" required>
                    </section>
                  </div>
                  <div class="form-actions-sticky">
                    <button type="submit">Review before saving</button>
                  </div>
                  <dialog id="form-review-dialog">
                    <div data-form-review-content></div>
                    <button type="submit" data-form-confirm-save>Save</button>
                  </dialog>
                </form>
              `);
              await page.evaluate(() => {
                window.gettext = s => s;
                window.ngettext = (s, p, n) => (n === 1 ? s : p);
                window.interpolate = (fmt, args) => fmt;
              });
              await page.addScriptTag({ path: 'static/js/form-sections.js' });
              await page.evaluate(() => {
                window.__reviewSubmitted = false;
                document.querySelector('form').addEventListener('submit', e => {
                  if (!e.defaultPrevented) {
                    window.__reviewSubmitted = true;
                    e.preventDefault();
                  }
                });
              });
              await page.locator('#id_title').focus();
              await page.keyboard.press('Enter');
              const reviewAfterEnter = await page.evaluate(() => ({
                dialogOpen: document.getElementById('form-review-dialog').open,
                submitted: window.__reviewSubmitted,
              }));
              assert.deepEqual(reviewAfterEnter, { dialogOpen: true, submitted: false });
              await page.locator('[data-form-confirm-save]').click();
              assert.equal(await page.evaluate(() => window.__reviewSubmitted), true);

              // D. Implicit Enter submit in module-settings.js opens confirm dialog instead of bypassing
              await page.setContent(`
                <form data-module-settings>
                  <button type="button" data-enable-all-modules hidden>Enable all</button>
                  <div>
                    <input type="checkbox" id="mod-fin" name="modules" value="finance" data-module-key="finance" data-module-ancestors="" data-saved="true">
                    <label for="mod-fin">Finance</label>
                  </div>
                  <input type="text" id="extra" value="x">
                  <section data-module-changes hidden>
                    <p data-module-count data-summary="%(enabled)s enabled, %(disabled)s disabled"></p>
                    <details data-module-list hidden>
                      <div data-module-enabled-wrap><ul data-module-enabled></ul></div>
                      <div data-module-disabled-wrap><ul data-module-disabled></ul></div>
                    </details>
                  </section>
                  <div><button type="submit">Save</button></div>
                  <dialog id="module-changes-dialog">
                    <p data-module-confirm-count></p>
                    <button type="submit" data-module-confirm>Apply module changes</button>
                  </dialog>
                </form>
              `);
              await page.addScriptTag({ path: 'static/js/module-settings.js' });
              await page.evaluate(() => {
                window.__modulesSubmitted = false;
                document.querySelector('form').addEventListener('submit', e => {
                  if (!e.defaultPrevented) {
                    window.__modulesSubmitted = true;
                    e.preventDefault();
                  }
                });
              });
              await page.locator('#extra').focus();
              await page.keyboard.press('Enter');
              const modAfterEnter = await page.evaluate(() => ({
                dialogOpen: document.getElementById('module-changes-dialog').open,
                submitted: window.__modulesSubmitted,
              }));
              assert.deepEqual(modAfterEnter, { dialogOpen: true, submitted: false });
              await page.locator('[data-module-confirm]').click();
              assert.equal(await page.evaluate(() => window.__modulesSubmitted), true);

              await browser.close();
              console.log('BROWSER_OK');
            })().catch(err => {
              console.error(err);
              process.exit(1);
            });
            """
        )
    )
    assert output == "BROWSER_OK"
