import Viewer from 'bpmn-js/lib/NavigatedViewer';
import 'bpmn-js/dist/assets/diagram-js.css';
import 'bpmn-js/dist/assets/bpmn-font/css/bpmn.css';
import './bpm-editor.css';
import { graphToBpmn } from './process-diagram-builder.mjs';
import govtic from './igovmanager-moddle.json';

const sameOriginUrl = raw => {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  try {
    const url = new URL(raw, window.location.href);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
    return url.origin === window.location.origin ? url.href : null;
  } catch { return null; }
};

const resolveConfigElement = root =>
  root.querySelector('script[type="application/json"], [data-bpm-config]')
  || (root.dataset.configId && document.getElementById(root.dataset.configId))
  || document.getElementById('bpm-config')
  || document.getElementById('bpm-editor-config');

const initBpmViewer = root => {
  if (!root || root.dataset.bpmInitialized === 'true') return;
  const configElement = resolveConfigElement(root);
  if (!configElement) return;
  root.dataset.bpmInitialized = 'true';
  const config = JSON.parse(configElement.textContent);
  const status = root.querySelector('[data-bpm-status]');
  const moddleExtensions = { govtic };
  const viewer = new Viewer({ container: root.querySelector('[data-bpm-canvas]'), moddleExtensions });
  let loaded = false;
  let userAdjustedView = false;
  let programmaticView = false;

  const fit = (targetViewer = viewer, minimum = 0, focus = null) => {
    const canvas = targetViewer.get('canvas');
    const { inner, outer } = canvas.viewbox(false);
    const scale = Math.max(minimum, Math.min(1, Math.max(1, outer.width - 64) / Math.max(1, inner.width), Math.max(1, outer.height - 64) / Math.max(1, inner.height)));
    const width = outer.width / scale, height = outer.height / scale;
    const start = (low, size, view, center) => (view >= size ? low + (size - view) / 2
      : center == null ? low - 32 / scale : Math.min(Math.max(center - view / 2, low - 32 / scale), low + size - view + 32 / scale));
    const apply = () => canvas.viewbox({
      x: start(inner.x, inner.width, width, focus && focus.x + focus.width / 2),
      y: start(inner.y, inner.height, height, focus && focus.y + focus.height / 2),
      width,
      height,
    });
    if (targetViewer === viewer) {
      programmaticView = true;
      try { apply(); } finally { programmaticView = false; }
    } else apply();
  };

  // Read-only diagrams open readable (R3-PROC-10), at the first activity holding waiting executions.
  const READABLE_ZOOM = 0.8;
  const initialView = () => {
    const registry = viewer.get('elementRegistry');
    fit(viewer, READABLE_ZOOM, Object.keys(config.overlays || {}).map(id => registry.get(id)).find(Boolean));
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

  viewer.on('canvas.viewbox.changed', () => {
    if (loaded && !programmaticView) userAdjustedView = true;
  });

  Promise.resolve().then(() => viewer.importXML(config.graph ? graphToBpmn(config.graph) : config.xml)).then(() => {
    loaded = true;
    const registry = viewer.get('elementRegistry');
    for (const [id, count] of Object.entries(config.overlays || {})) {
      if (!registry.get(id)) continue;
      const badge = document.createElement('span');
      badge.className = 'bpm-overlay-badge';
      badge.textContent = count;
      const label = (root.dataset.overlayLabel || '{count}').replace('{count}', String(count));
      badge.title = label;
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', label);
      viewer.get('overlays').add(id, { position: { top: -10, right: 10 }, html: badge, scale: { min: 1 } });
      viewer.get('canvas').addMarker(id, 'bpm-overlay-active');
    }
    for (const id of Object.keys(config.links || {})) {
      if (registry.get(id) && sameOriginUrl(config.links[id])) viewer.get('canvas').addMarker(id, 'bpm-element-link');
    }
    for (const id of config.done || []) if (registry.get(id)) viewer.get('canvas').addMarker(id, 'bpm-overlay-done');
    for (const id of config.incidents || []) {
      if (!registry.get(id)) continue;
      const incidentLabel = root.dataset.incident || 'Incident';
      const badge = Object.assign(document.createElement('span'), { className: 'bpm-incident-badge', textContent: '!', title: incidentLabel });
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', incidentLabel);
      viewer.get('overlays').add(id, { position: { top: -10, left: -10 }, html: badge, scale: { min: 1 } });
      viewer.get('canvas').addMarker(id, 'bpm-overlay-incident');
    }
    userAdjustedView = false;
    initialView();
    announce(root.dataset.ready);
  }).catch(error => announce(`${root.dataset.loadError} ${error.message}`, true));

  let resizeTimer;
  const canvasElement = root.querySelector('[data-bpm-canvas]');
  if (canvasElement && typeof ResizeObserver === 'function') {
    let lastWidth = canvasElement.clientWidth;
    const resizeObserver = new ResizeObserver(() => {
      if (!root.isConnected) { resizeObserver.disconnect(); return; }
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!loaded || !root.isConnected) return;
        const width = canvasElement.clientWidth;
        if (!width) { lastWidth = 0; return; }
        viewer.get('canvas').resized();
        if (!userAdjustedView || lastWidth === 0) initialView();
        lastWidth = width;
      }, 100);
    });
    resizeObserver.observe(canvasElement);
  }

  root.querySelector('[data-bpm-fit]')?.addEventListener('click', () => {
    if (!loaded) return;
    userAdjustedView = false;
    fit();
  });
  root.querySelectorAll('[data-bpm-zoom]').forEach(button => button.addEventListener('click', () => {
    if (!loaded) return;
    userAdjustedView = true;
    const canvas = viewer.get('canvas');
    canvas.zoom(Math.min(4, Math.max(0.1, canvas.zoom() * Number(button.dataset.bpmZoom))), 'auto');
  }));
  viewer.on('element.click', event => {
    const target = sameOriginUrl(config.links?.[event.element.id]);
    if (target) { window.location.assign(target); return; }
    const step = document.getElementById(`step-${event.element.id}`);
    if (step) { step.scrollIntoView({ block: 'center' }); step.focus({ preventScroll: true }); }
  });
  root.querySelector('[data-bpm-download]')?.addEventListener('click', async () => {
    try { const { xml } = await viewer.saveXML({ format: true }); download(xml, 'application/xml', 'process.bpmn'); }
    catch {
      try { download(config.xml || graphToBpmn(config.graph), 'application/xml', 'process-saved.bpmn'); }
      catch (error) { announce(error.message, true); }
    }
  });
  root.querySelector('[data-bpm-svg]')?.addEventListener('click', async () => {
    try { const { svg } = await viewer.saveSVG(); download(svg, 'image/svg+xml', 'process.svg'); }
    catch (error) { announce(error.message, true); }
  });

  let baselineViewer;
  let baselineResizeObserver;
  root.querySelector('[data-bpm-comparison]')?.addEventListener('toggle', async event => {
    if (!event.target.open) return;
    try {
      const baselineCanvas = root.querySelector('[data-bpm-baseline]');
      if (!baselineViewer) {
        baselineViewer = new Viewer({ container: baselineCanvas, moddleExtensions });
        await baselineViewer.importXML(config.baseline);
        if (baselineCanvas && typeof ResizeObserver === 'function') {
          let baselineTimer;
          baselineResizeObserver = new ResizeObserver(() => {
            if (!root.isConnected) { baselineResizeObserver.disconnect(); return; }
            clearTimeout(baselineTimer);
            baselineTimer = setTimeout(() => {
              if (!root.isConnected || !baselineCanvas.clientWidth) return;
              baselineViewer.get('canvas').resized();
            }, 100);
          });
          baselineResizeObserver.observe(baselineCanvas);
        }
      }
      fit(baselineViewer);
    } catch (error) { announce(error.message, true); }
  });
};

const initAllBpmViewers = (scope = document) => {
  if (scope.matches?.('[data-bpm-editor]')) initBpmViewer(scope);
  scope.querySelectorAll?.('[data-bpm-editor]').forEach(initBpmViewer);
};

initAllBpmViewers();
document.addEventListener('htmx:load', event => initAllBpmViewers(event.detail?.elt || document));
