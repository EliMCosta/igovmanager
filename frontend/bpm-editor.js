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
import BpmnFactory from 'bpmn-js/lib/features/modeling/BpmnFactory';
import { graphToBpmn } from './process-diagram-builder.mjs';
import ExecutionProperties from './bpm-properties';
import govtic from './igovmanager-moddle.json';

const resolveConfigElement = root =>
  root.querySelector('script[type="application/json"], [data-bpm-config]')
  || (root.dataset.configId && document.getElementById(root.dataset.configId))
  || document.getElementById('bpm-config')
  || document.getElementById('bpm-editor-config');

const initBpmEditor = root => {
  if (!root || root.dataset.bpmInitialized === 'true') return;
  const configElement = resolveConfigElement(root);
  if (!configElement) return;
  root.dataset.bpmInitialized = 'true';
  const config = JSON.parse(configElement.textContent);
  const scope = root.closest('main') || document;
  const status = root.querySelector('[data-bpm-status]');
  const saveButton = root.querySelector('[data-bpm-save]');
  const source = root.querySelector('[data-bpm-source]');
  // What approval would refuse in the saved model, each { element, text }, from the server; null when the
  // model does not run on the platform.
  let problems = config.problems || [];
  const processOf = node => { while (node && node.$type !== 'bpmn:Process') node = node.$parent; return node; };
  const rules = { 'start-event-required': startEvent, 'end-event-required': endEvent,
    'no-disconnected': noDisconnected, 'label-required': labelRequired,
    // The server's problems as badges on their elements; the linter runs the rules again on each change.
    platform: () => ({ check(node, reporter) {
      for (const problem of problems) if (problem.element === node.id) reporter.report(node.id, problem.text);
    } }),
    'typed-task': () => ({ check(node, reporter) {
      if (node.$type === 'bpmn:Task' && processOf(node)?.isExecutable) reporter.report(node.id, 'Only recorded: a generic task does nothing on the platform.');
    } }) };
  const linting = { bpmnlint: { config: { rules: Object.fromEntries(Object.keys(rules).map(key => [key, key === 'platform' ? 'error' : 'warn'])) },
    resolver: { resolveRule(pkg, name) { if (pkg !== 'bpmnlint' || !rules[name]) throw new Error('Unknown modeling rule'); return rules[name]; } } }, active: true };
  // The properties panel and linter read their texts through `translate`; the page supplies them translated.
  const textsElement = root.querySelector('[data-bpm-translations]') || document.getElementById('bpm-translations');
  const texts = JSON.parse(textsElement?.textContent || '{}');
  const translate = (template, replacements = {}) =>
    (texts[template] || template).replace(/{([^}]+)}/g, (match, key) => replacements[key] ?? match);
  // New elements get the readable code of their type (UT-0003) from the process sequence; the server
  // confirms or recodes it on save. Codes are not editable, so the panel hides the id fields; "Run on
  // the platform" in the Execution group replaces the library's Executable checkbox.
  let nextCode = config.next_seq || 1;
  const codePrefix = type => {
    const name = type.startsWith('bpmn:') ? type.slice(5) : '';
    return name && (config.prefixes?.[name[0].toLowerCase() + name.slice(1)]
      || (/(Task|Activity|SubProcess|Transaction)$/.test(name) ? 'A' : /Event$/.test(name) ? 'EV' : /Gateway$/.test(name) ? 'G' : ''));
  };
  function CodedBpmnFactory(moddle) { BpmnFactory.call(this, moddle); }
  CodedBpmnFactory.prototype = Object.create(BpmnFactory.prototype);
  CodedBpmnFactory.$inject = ['moddle'];
  CodedBpmnFactory.prototype._ensureId = function (element) {
    const prefix = !element.id && codePrefix(element.$type);
    if (!prefix) { BpmnFactory.prototype._ensureId.call(this, element); return; }
    do { element.id = `${prefix}-${String(nextCode++).padStart(4, '0')}`; } while (this._model.ids.assigned(element.id));
    this._model.ids.claim(element.id, element);
  };
  function ReadOnlyCodes(propertiesPanel) { propertiesPanel.registerProvider(400, this); }
  ReadOnlyCodes.$inject = ['propertiesPanel'];
  ReadOnlyCodes.prototype.getGroups = () => groups => {
    const general = groups.find(group => group.id === 'general');
    if (general) general.entries = general.entries.filter(entry => !['id', 'processId', 'isExecutable'].includes(entry.id));
    return groups;
  };
  // In an executable process the "Change element" menu offers only what the platform runs: the compiler's
  // elements and, where each event stands, the event definitions it takes (bpms_compile ALLOWED and EVENTS).
  const RUNS = new Set(['task', 'user-task', 'service-task', 'send-task', 'receive-task', 'manual-task', 'call-activity',
    'collapsed-subprocess', 'expanded-subprocess', 'subprocess', 'exclusive-gateway', 'parallel-gateway', 'event-based-gateway',
    'none-start', 'message-start', 'timer-start', 'conditional-start', 'none-end', 'error-end', 'message-intermediate-catch',
    'message-intermediate-throw', 'timer-intermediate-catch', 'conditional-intermediate-catch', 'message-boundary',
    'timer-boundary', 'conditional-boundary', 'error-boundary', 'non-interrupting-message-boundary',
    'non-interrupting-timer-boundary', 'non-interrupting-conditional-boundary', 'sequence-flow', 'default-flow',
    'conditional-flow', 'data-object-reference', 'data-store-reference', 'expanded-pool'].map(id => `replace-with-${id}`)
    .concat('toggle-non-interrupting', 'toggle-is-collection'));  // the header's markers: no loops, no multiplicity
  function RunnableReplace(popupMenu) { popupMenu.registerProvider('bpmn-replace', 500, this); }  // after the library's
  RunnableReplace.$inject = ['popupMenu'];
  RunnableReplace.prototype.getPopupMenuEntries = RunnableReplace.prototype.getPopupMenuHeaderEntries = target => entries =>
    ((target.businessObject?.processRef || processOf(target.businessObject))?.isExecutable
      ? Object.fromEntries(Object.entries(entries).filter(([id]) => RUNS.has(id))) : entries);
  // The govtic: attributes of executable models; only the editor gets their properties group.
  const moddleExtensions = { govtic };
  const modeler = config.editable ? new Modeler({ container: root.querySelector('[data-bpm-canvas]'),
    propertiesPanel: { parent: root.querySelector('[data-bpm-properties]') }, moddleExtensions,
    additionalModules: [BpmnPropertiesPanelModule, BpmnPropertiesProviderModule, lintModule,
      { translate: ['value', translate], bpmnFactory: ['type', CodedBpmnFactory], govticConfig: ['value', config],
        __init__: ['readOnlyCodes', 'executionProperties', 'runnableReplace'], readOnlyCodes: ['type', ReadOnlyCodes],
        executionProperties: ['type', ExecutionProperties], runnableReplace: ['type', RunnableReplace] }], linting })
    : new Viewer({ container: root.querySelector('[data-bpm-canvas]'), moddleExtensions });
  let dirty = false;
  let sequence = 0;
  let busy = false;
  let loaded = false;
  let sourceDirty = false;
  // Fits the diagram, but never below ``minimum`` zoom: a wider diagram then starts at ``focus``
  // (or its left/top edge) and is dragged or scrolled, instead of shrinking into unreadable labels.
  // The editor's open palette floats over the canvas's left edge: the diagram fits beside it.
  const fit = (viewer = modeler, minimum = 0, focus = null) => {
    const canvas = viewer.get('canvas');
    const { inner, outer } = canvas.viewbox(false);
    const palette = canvas.getContainer().querySelector('.djs-palette');
    const left = palette?.offsetWidth ? palette.offsetLeft + palette.offsetWidth : 0;
    const scale = Math.max(minimum, Math.min(1, Math.max(1, outer.width - left - 64) / Math.max(1, inner.width), Math.max(1, outer.height - 64) / Math.max(1, inner.height)));
    const width = (outer.width - left) / scale, height = outer.height / scale;
    const start = (low, size, view, center) => (view >= size ? low + (size - view) / 2
      : center == null ? low - 32 / scale : Math.min(Math.max(center - view / 2, low - 32 / scale), low + size - view + 32 / scale));
    canvas.viewbox({ x: start(inner.x, inner.width, width, focus && focus.x + focus.width / 2) - left / scale,
      y: start(inner.y, inner.height, height, focus && focus.y + focus.height / 2), width: outer.width / scale, height });
  };
  // Read-only diagrams open readable (R3-PROC-10), at the first activity holding waiting executions.
  const READABLE_ZOOM = 0.8;
  const initialView = () => {
    if (config.editable) { fit(); return; }
    const registry = modeler.get('elementRegistry');
    fit(modeler, READABLE_ZOOM, Object.keys(config.overlays || {}).map(id => registry.get(id)).find(Boolean));
  };
  const announce = (text, error = false) => {
    if (!status) return;
    status.textContent = text;
    status.classList.toggle('bpm-error', error);
  };
  const download = (content, type, name) => {
    const url = URL.createObjectURL(new Blob([content], { type }));
    const a = document.createElement('a'); a.href = url; a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  // "What this process will do" tells the model as saved when the page opened: a change leaves it behind.
  const summary = config.editable ? scope.querySelector('[data-bpm-summary]') : null;
  const markDirty = () => {
    dirty = true; sequence += 1; announce(root.dataset.unsaved); if (saveButton) saveButton.disabled = busy;
    if (summary) summary.hidden = true;
  };
  const load = async xml => { await modeler.importXML(xml); fit(); if (source) source.value = xml; };
  const save = async () => {
    if (busy || !loaded) return false;
    busy = true; if (saveButton) saveButton.disabled = true;
    const atSave = sequence;
    try {
      if (sourceDirty) { await load(source.value); sourceDirty = false; }
      const { xml } = await modeler.saveXML({ format: true });
      const csrf = (scope.querySelector('[name=csrfmiddlewaretoken]') || document.querySelector('[name=csrfmiddlewaretoken]'))?.value || '';
      const result = await fetch(config.url, { method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf }, body: JSON.stringify({ xml, version: config.version }) });
      const data = await result.json().catch(() => ({}));
      if (!result.ok || data.version === undefined) throw new Error(data.error || root.dataset.failed);
      config.version = data.version;
      scope.querySelectorAll('[data-bpm-decision] [name=version], [data-bpm-version]').forEach(input => { input.value = data.version; });
      showProblems(data.problems);
      dirty = sequence !== atSave;
      if (data.xml && !dirty) {
        // The server coded some elements: show its version, keeping the view.
        const viewbox = modeler.get('canvas').viewbox();
        loaded = false;
        try { await modeler.importXML(data.xml); } finally { loaded = true; }
        modeler.get('canvas').viewbox(viewbox);
        if (source) source.value = data.xml;
      } else if (source && !dirty) source.value = xml;
      modeler.get('linting').update();
      // A notice of the server's, such as a model no longer edited as steps, follows the saved message.
      announce(dirty ? root.dataset.unsaved : [root.dataset.saved, data.notice].filter(Boolean).join(' '));
      return !dirty;
    } catch (error) {
      const message = error.message && error.message !== root.dataset.failed ? `${root.dataset.failed} ${error.message}` : root.dataset.failed;
      announce(message, true);
      return false;
    } finally { busy = false; if (saveButton) saveButton.disabled = !dirty; }
  };
  // The problem list under the diagram: each item selects its element and scrolls it into view.
  const problemList = root.querySelector('[data-bpm-problems]');
  const showProblems = list => {
    problems = list || [];
    if (!problemList) return;
    problemList.hidden = !list;
    const items = problemList.querySelector('ul');
    items.replaceChildren(...problems.map(({ element, text }) => {
      const item = document.createElement('li');
      const button = Object.assign(document.createElement('button'), { type: 'button', className: 'bpm-problem', textContent: text });
      button.dataset.element = element || '';
      item.append(button);
      return item;
    }));
    items.hidden = !problems.length;
    problemList.querySelector('[data-bpm-problems-none]').hidden = !!problems.length;
  };
  problemList?.addEventListener('click', event => {
    const element = loaded && modeler.get('elementRegistry').get(event.target.closest('[data-element]')?.dataset.element || '');
    if (!element) return;
    modeler.get('selection').select(element);
    modeler.get('canvas').scrollToElement(element);
    root.querySelector('[data-bpm-canvas]').scrollIntoView({ block: 'nearest' });
  });
  // Numbering continues after the highest code in the diagram (a reload, an imported file).
  modeler.on('import.parse.complete', ({ elementsById = {} }) => {
    for (const id of Object.keys(elementsById)) nextCode = Math.max(nextCode, (Number(/^[A-Z]{1,3}-(\d{4,})$/.exec(id)?.[1]) || 0) + 1);
  });
  modeler.on('commandStack.changed', () => { if (loaded) markDirty(); });
  const contextLink = config.editable ? scope.querySelector('[data-bpm-context]') : null;
  const elementCode = config.editable ? scope.querySelector('[data-bpm-element-code]') : null;
  if (contextLink) {
    const contextUrl = contextLink.href;
    modeler.on('selection.changed', event => {
      const url = new URL(contextUrl);
      const id = event.newSelection.length === 1 && event.newSelection[0].businessObject.id;
      if (id) url.searchParams.set('element', id);
      contextLink.href = url.href;
      if (elementCode) {
        elementCode.hidden = !id;
        elementCode.querySelector('.record-code').textContent = id ? `${config.process_code}.${id}` : '';
      }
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
    // Elements a process instance has already passed through, and the flows it took.
    for (const id of config.done || []) if (registry.get(id)) modeler.get('canvas').addMarker(id, 'bpm-overlay-done');
    // Elements an open incident holds: a red outline and a "!" badge.
    for (const id of config.incidents || []) {
      if (!registry.get(id)) continue;
      const badge = Object.assign(document.createElement('span'), { className: 'bpm-incident-badge', textContent: '!', title: root.dataset.incident || '' });
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', badge.title);
      modeler.get('overlays').add(id, { position: { top: -10, left: -10 }, html: badge, scale: { min: 1 } });
      modeler.get('canvas').addMarker(id, 'bpm-overlay-incident');
    }
    if (config.editable && root.clientWidth < 600) modeler.get('palette').close();  // before the fit, which skirts it
    initialView();
    announce(root.dataset.ready);
  }).catch(error => announce(`${root.dataset.loadError} ${error.message}`, true));
  let resizeTimer;
  const canvasElement = root.querySelector('[data-bpm-canvas]');
  if (canvasElement && typeof ResizeObserver === 'function') {
    new ResizeObserver(() => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!loaded) return;
        modeler.get('canvas').resized();
        if (config.editable && root.clientWidth < 600) modeler.get('palette').close();
        initialView();
      }, 100);
    }).observe(canvasElement);
  }
  saveButton?.addEventListener('click', save);
  root.querySelector('[data-bpm-tools]')?.addEventListener('click', () => modeler.get('palette').toggle());
  root.querySelector('[data-bpm-fit]')?.addEventListener('click', () => fit());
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
    if (file.size > 2000000) { announce(translate('BPMN: maximum 2 MB.'), true); return; }
    try { await load(await file.text()); markDirty(); }
    catch (error) { announce(error.message, true); }
  });
  root.querySelector('[data-bpm-apply]')?.addEventListener('click', async () => {
    try { await load(source.value); sourceDirty = false; markDirty(); } catch (error) { announce(error.message, true); }
  });
  source?.addEventListener('input', () => { sourceDirty = true; markDirty(); });
  if (config.editable) {
    scope.querySelector('[data-bpm-decision]')?.addEventListener('submit', async event => {
      if (!dirty) return;
      event.preventDefault();
      if (await save()) event.target.requestSubmit(event.submitter);
    });
    window.addEventListener('beforeunload', event => { if (dirty) { event.preventDefault(); event.returnValue = ''; } });
  }
  let baselineViewer;
  root.querySelector('[data-bpm-comparison]')?.addEventListener('toggle', async event => {
    if (!event.target.open) return;
    try {
      if (!baselineViewer) { baselineViewer = new Viewer({ container: root.querySelector('[data-bpm-baseline]'), moddleExtensions }); await baselineViewer.importXML(config.baseline); }
      fit(baselineViewer);
    } catch (error) { announce(error.message, true); }
  });
};

const initAllBpmEditors = (scope = document) => {
  if (scope.matches?.('[data-bpm-editor]')) initBpmEditor(scope);
  scope.querySelectorAll?.('[data-bpm-editor]').forEach(initBpmEditor);
};

initAllBpmEditors();
document.addEventListener('htmx:load', event => initAllBpmEditors(event.detail?.elt || document));
