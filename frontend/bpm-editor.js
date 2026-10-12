import Modeler from 'bpmn-js/lib/Modeler';
import Viewer from 'bpmn-js/lib/NavigatedViewer';
import { BpmnPropertiesPanelModule, BpmnPropertiesProviderModule } from 'bpmn-js-properties-panel';
import lintModule from 'bpmn-js-bpmnlint';
import startEvent from 'bpmnlint/rules/start-event-required';
import endEvent from 'bpmnlint/rules/end-event-required';
import noDisconnected from 'bpmnlint/rules/no-disconnected';
import labelRequired from 'bpmnlint/rules/label-required';
import 'bpmn-js/dist/assets/diagram-js.css';
import 'bpmn-js/dist/assets/bpmn-font/css/bpmn.css';
import '@bpmn-io/properties-panel/dist/assets/properties-panel.css';
import 'bpmn-js-bpmnlint/dist/assets/css/bpmn-js-bpmnlint.css';
import './bpm-editor.css';
import { graphToBpmn } from './process-diagram-builder';

const root = document.querySelector('[data-bpm-editor]');
if (root) {
  const config = JSON.parse(document.getElementById('bpm-config').textContent);
  const status = root.querySelector('[data-bpm-status]');
  const saveButton = root.querySelector('[data-bpm-save]');
  const source = root.querySelector('[data-bpm-source]');
  const rules = { 'start-event-required': startEvent, 'end-event-required': endEvent,
    'no-disconnected': noDisconnected, 'label-required': labelRequired };
  const linting = { bpmnlint: { config: { rules: Object.fromEntries(Object.keys(rules).map(key => [key, 'warn'])) },
    resolver: { resolveRule(pkg, name) { if (pkg !== 'bpmnlint' || !rules[name]) throw new Error('Unknown modeling rule'); return rules[name]; } } }, active: true };
  // The properties panel and linter read their texts through `translate`; the page supplies them translated.
  const texts = JSON.parse(document.getElementById('bpm-translations')?.textContent || '{}');
  const translate = (template, replacements = {}) =>
    (texts[template] || template).replace(/{([^}]+)}/g, (match, key) => replacements[key] ?? match);
  const modeler = config.editable ? new Modeler({ container: root.querySelector('[data-bpm-canvas]'),
    propertiesPanel: { parent: root.querySelector('[data-bpm-properties]') },
    additionalModules: [BpmnPropertiesPanelModule, BpmnPropertiesProviderModule, lintModule,
      { translate: ['value', translate] }], linting })
    : new Viewer({ container: root.querySelector('[data-bpm-canvas]') });
  let dirty = false;
  let sequence = 0;
  let busy = false;
  let loaded = false;
  let sourceDirty = false;
  // Fits the diagram, but never below ``minimum`` zoom: a wider diagram then starts at ``focus``
  // (or its left/top edge) and is dragged or scrolled, instead of shrinking into unreadable labels.
  const fit = (viewer = modeler, minimum = 0, focus = null) => {
    const canvas = viewer.get('canvas');
    const { inner, outer } = canvas.viewbox(false);
    const scale = Math.max(minimum, Math.min(1, Math.max(1, outer.width - 64) / Math.max(1, inner.width), Math.max(1, outer.height - 64) / Math.max(1, inner.height)));
    const width = outer.width / scale, height = outer.height / scale;
    const start = (low, size, view, center) => (view >= size ? low + (size - view) / 2
      : center === undefined ? low - 32 / scale : Math.min(Math.max(center - view / 2, low - 32 / scale), low + size - view + 32 / scale));
    canvas.viewbox({ x: start(inner.x, inner.width, width, focus && focus.x + focus.width / 2),
      y: start(inner.y, inner.height, height, focus && focus.y + focus.height / 2), width, height });
  };
  // Read-only diagrams open readable (R3-PROC-10), at the first activity holding waiting executions.
  const READABLE_ZOOM = 0.8;
  const initialView = () => {
    if (config.editable) { fit(); return; }
    const registry = modeler.get('elementRegistry');
    fit(modeler, READABLE_ZOOM, Object.keys(config.overlays || {}).map(id => registry.get(id)).find(Boolean));
  };
  const announce = (text, error = false) => { status.textContent = text; status.classList.toggle('bpm-error', error); };
  const download = (content, type, name) => {
    const url = URL.createObjectURL(new Blob([content], { type }));
    const a = document.createElement('a'); a.href = url; a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const markDirty = () => { dirty = true; sequence += 1; announce(root.dataset.unsaved); if (saveButton) saveButton.disabled = busy; };
  const load = async xml => { await modeler.importXML(xml); fit(); if (source) source.value = xml; };
  const save = async () => {
    if (busy || !loaded) return false;
    busy = true; saveButton.disabled = true;
    const atSave = sequence;
    try {
      if (sourceDirty) { await load(source.value); sourceDirty = false; }
      const { xml } = await modeler.saveXML({ format: true });
      const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
      const result = await fetch(config.url, { method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf }, body: JSON.stringify({ xml, version: config.version }) });
      const data = await result.json();
      if (!result.ok) throw new Error(data.error || root.dataset.failed);
      config.version = data.version;
      document.querySelectorAll('[data-bpm-decision] [name=version], [data-bpm-version]').forEach(input => { input.value = data.version; });
      dirty = sequence !== atSave;
      if (source && !dirty) source.value = xml;
      announce(dirty ? root.dataset.unsaved : root.dataset.saved);
      return !dirty;
    } catch (error) { announce(`${root.dataset.failed} ${error.message}`, true); return false; }
    finally { busy = false; saveButton.disabled = !dirty; }
  };
  modeler.on('commandStack.changed', () => { if (loaded) markDirty(); });
  const contextLink = document.querySelector('[data-bpm-context]');
  if (contextLink) {
    const contextUrl = contextLink.href;
    modeler.on('selection.changed', event => {
      const url = new URL(contextUrl);
      if (event.newSelection.length === 1) url.searchParams.set('element', event.newSelection[0].id);
      contextLink.href = url.href;
    });
  }
  Promise.resolve().then(() => load(config.graph ? graphToBpmn(config.graph) : config.xml)).then(() => {
    loaded = true;
    // Read-only queue badges on elements validated server-side against this diagram version.
    const registry = modeler.get('elementRegistry');
    for (const [id, count] of Object.entries(config.overlays || {})) {
      if (!registry.get(id)) continue;
      const badge = document.createElement('span');
      badge.className = 'bpm-overlay-badge';
      badge.textContent = count;
      modeler.get('overlays').add(id, { position: { top: -10, right: 10 }, html: badge, scale: { min: 1 } });
      modeler.get('canvas').addMarker(id, 'bpm-overlay-active');
    }
    initialView();
    if (config.editable && root.clientWidth < 600) modeler.get('palette').close();
    announce(root.dataset.ready);
  }).catch(error => announce(`${root.dataset.loadError} ${error.message}`, true));
  let resizeTimer;
  new ResizeObserver(() => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (!loaded) return;
      modeler.get('canvas').resized();
      initialView();
      if (config.editable && root.clientWidth < 600) modeler.get('palette').close();
    }, 100);
  }).observe(root.querySelector('[data-bpm-canvas]'));
  saveButton?.addEventListener('click', save);
  root.querySelector('[data-bpm-tools]')?.addEventListener('click', () => modeler.get('palette').toggle());
  root.querySelector('[data-bpm-fit]').addEventListener('click', () => fit());
  root.querySelectorAll('[data-bpm-zoom]').forEach(button => button.addEventListener('click', () => {
    if (!loaded) return;
    const canvas = modeler.get('canvas');
    canvas.zoom(Math.min(4, Math.max(0.1, canvas.zoom() * Number(button.dataset.bpmZoom))), 'auto');
  }));
  modeler.on('element.click', event => {
    const target = config.links?.[event.element.id];
    if (target) { window.location.assign(target); return; }
    const step = document.getElementById(`step-${event.element.id}`);
    if (step) { step.scrollIntoView({ block: 'center' }); step.focus({ preventScroll: true }); }
  });
  root.querySelector('[data-bpm-download]')?.addEventListener('click', async () => {
    try { const { xml } = await modeler.saveXML({ format: true }); download(xml, 'application/xml', config.editable ? 'process-working-copy.bpmn' : 'process.bpmn'); }
    catch {
      try { download(config.xml || graphToBpmn(config.graph), 'application/xml', 'process-saved.bpmn'); }
      catch (error) { announce(error.message, true); }
    }
  });
  root.querySelector('[data-bpm-svg]')?.addEventListener('click', async () => {
    try { const { svg } = await modeler.saveSVG(); download(svg, 'image/svg+xml', 'process.svg'); }
    catch (error) { announce(error.message, true); }
  });
  root.querySelector('[data-bpm-import]')?.addEventListener('change', async event => {
    const file = event.target.files[0];
    if (!file) return;
    if (file.size > 2000000) { announce('BPMN: maximum 2 MB.', true); return; }
    try { await load(await file.text()); markDirty(); }
    catch (error) { announce(error.message, true); }
  });
  root.querySelector('[data-bpm-apply]')?.addEventListener('click', async () => {
    try { await load(source.value); sourceDirty = false; markDirty(); } catch (error) { announce(error.message, true); }
  });
  source?.addEventListener('input', () => { sourceDirty = true; markDirty(); });
  document.querySelector('[data-bpm-decision]')?.addEventListener('submit', async event => {
    if (!dirty) return;
    event.preventDefault();
    if (await save()) event.target.requestSubmit(event.submitter);
  });
  window.addEventListener('beforeunload', event => { if (dirty) { event.preventDefault(); event.returnValue = ''; } });
  let baselineViewer;
  root.querySelector('[data-bpm-comparison]')?.addEventListener('toggle', async event => {
    if (!event.target.open) return;
    try {
      if (!baselineViewer) { baselineViewer = new Viewer({ container: root.querySelector('[data-bpm-baseline]') }); await baselineViewer.importXML(config.baseline); }
      fit(baselineViewer);
    } catch (error) { announce(error.message, true); }
  });
}
