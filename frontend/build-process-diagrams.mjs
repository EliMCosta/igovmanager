// Generate and render every catalog diagram with the same graph builder as the browser.
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { build } from 'esbuild';
import { chromium } from '@playwright/test';
import { graphToBpmn, resolveCatalogGraph } from './process-diagram-builder.mjs';

const root = 'governance/process_reference';
const catalog = JSON.parse(await readFile(`${root}/catalog.json`, 'utf8'));
const screenshots = process.argv.includes('--screenshots');
const validateOnly = process.argv.includes('--validate-only');
// --check fails when a committed diagram differs from the generated one, without writing.
const check = process.argv.includes('--check');
const drifted = [];
const requested = process.argv.filter(arg => arg.startsWith('--key=')).map(arg => arg.slice(6));
const drawings = catalog.entries.filter(entry => ['PROCESS', 'ACTIVITY'].includes(entry.level) && (!requested.length || requested.includes(entry.key)));
if (requested.some(key => !drawings.some(entry => entry.key === key))) throw new Error('Unknown diagram key.');
const bundle = await build({ stdin: { contents: "import Viewer from 'bpmn-js/lib/NavigatedViewer'; import { inspectDiagram, requireClearDiagram } from './frontend/process-diagram-validation.mjs'; window.Viewer = Viewer; window.inspectDiagram = inspectDiagram; window.requireClearDiagram = requireClearDiagram;", resolveDir: resolve('.') }, bundle: true, write: false, format: 'iife' });
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  await page.setContent('<div id="canvas" style="width:1600px;height:1000px"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  // Localized diagrams keep the English label bounds, so each label reserves the largest wrapped size of its translations.
  const translations = await Promise.all(['pt_BR', 'es'].map(async language => new Map((await readFile(`locale/${language}/LC_MESSAGES/django.po`, 'utf8')).split(/\n\n+/)
    .filter(block => block.startsWith('msgctxt "process reference"')).map(block => ['msgid', 'msgstr'].map(field => (block.match(new RegExp(`^${field} ((?:".*"\\n?)+)`, 'm'))?.[1] || '""').trim().split('\n').map(part => JSON.parse(part)).join(''))))));
  const texts = [...new Set(catalog.entries.flatMap(entry => (entry.flows || []).map(flow => flow.label).filter(Boolean)))];
  const label_sizes = Object.fromEntries(await page.evaluate(rows => {
    const context = document.createElement('canvas').getContext('2d'), width = text => context.measureText(text).width;
    context.font = '11px Arial, sans-serif';
    // bpmn-js fills each 90 px line with whole words.
    const wrap = text => { const lines = []; for (const word of text.split(' ')) { const line = lines.at(-1); if (line !== undefined && width(`${line} ${word}`) <= 90) lines[lines.length - 1] = `${line} ${word}`; else lines.push(word); } return lines; };
    return rows.map(([text, ...localized]) => { const wrapped = [text, ...localized].map(wrap); return [text, [Math.max(...wrapped.flat().map(width)), Math.max(...wrapped.map(lines => lines.length))]]; });
  }, texts.map(text => [text, ...translations.map(map => map.get(text) || text)])));
  await mkdir(`${root}/diagrams`, { recursive: true });
  const artifacts = 'artifacts/tests/process-reference/diagrams';
  if (screenshots) await mkdir(artifacts, { recursive: true });
  for (const entry of drawings) {
    const graph = resolveCatalogGraph(entry, catalog.entries);
    for (const drawn of [graph, ...graph.called_graphs]) drawn.label_sizes = label_sizes;
    const xml = graphToBpmn(graph);
    const rendered = await page.evaluate(async xml => {
      const viewer = new window.Viewer({ container: '#canvas' });
      window.lastViewer = viewer;
      const { warnings } = await viewer.importXML(xml);
      if (warnings.length) throw new Error(warnings.map(w => w.message).join('; '));
      window.requireClearDiagram(window.inspectDiagram(viewer.get('elementRegistry')));
      viewer.get('canvas').zoom('fit-viewport');
      return { svg: (await viewer.saveSVG()).svg, xml: (await viewer.saveXML({ format: true })).xml };
    }, xml);
    const target = `${root}/diagrams/${entry.key}.bpmn`;
    if (check && rendered.xml !== await readFile(target, 'utf8').catch(() => null)) drifted.push(entry.key);
    if (!validateOnly && !check) await writeFile(target, rendered.xml);
    if (screenshots) {
      await writeFile(`${artifacts}/${entry.key}.svg`, rendered.svg);
      await page.screenshot({ path: `${artifacts}/${entry.key}.png` });
    }
    await page.evaluate(() => window.lastViewer.destroy());
    if (!check) console.log(`Validated ${entry.key}${validateOnly ? '' : ' and saved'}.`);
  }
  if (drifted.length) {
    console.error(`${drifted.length} committed diagrams differ from the generator; run node frontend/build-process-diagrams.mjs:\n${drifted.join('\n')}`);
    process.exitCode = 1;
  }
  console.log(`${validateOnly || check ? "Validated" : "Generated and validated"} ${drawings.length} diagrams (${catalog.version}).`);
} finally { await browser.close(); }
