// Generate and render every catalog diagram with the same graph builder as the browser.
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { build } from 'esbuild';
import { chromium } from '@playwright/test';
import { graphToBpmn, resolveCatalogGraph } from './process-diagram-builder.js';

const root = 'governance/process_reference';
const catalog = JSON.parse(await readFile(`${root}/catalog.json`, 'utf8'));
const screenshots = process.argv.includes('--screenshots');
const drawings = catalog.entries.filter(entry => ['PROCESS', 'ACTIVITY'].includes(entry.level));
const bundle = await build({ stdin: { contents: "import Viewer from 'bpmn-js/lib/NavigatedViewer'; window.Viewer = Viewer;", resolveDir: resolve('.') }, bundle: true, write: false, format: 'iife' });
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  await page.setContent('<div id="canvas" style="width:1600px;height:1000px"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await mkdir(`${root}/diagrams`, { recursive: true });
  const artifacts = 'artifacts/tests/process-reference/diagrams';
  if (screenshots) await mkdir(artifacts, { recursive: true });
  for (const entry of drawings) {
    const xml = graphToBpmn(resolveCatalogGraph(entry, catalog.entries));
    const rendered = await page.evaluate(async xml => {
      const viewer = new window.Viewer({ container: '#canvas' });
      window.lastViewer = viewer;
      const { warnings } = await viewer.importXML(xml);
      if (warnings.length) throw new Error(warnings.map(w => w.message).join('; '));
      for (const shape of viewer.get('elementRegistry').filter(element => element.type.endsWith('Gateway') && element.label)) {
        const { label } = shape;
        if (label.x < shape.x + shape.width && label.x + label.width > shape.x && label.y < shape.y + shape.height && label.y + label.height > shape.y) {
          throw new Error(`Gateway label overlaps ${shape.id}`);
        }
      }
      viewer.get('canvas').zoom('fit-viewport');
      return { svg: (await viewer.saveSVG()).svg, xml: (await viewer.saveXML({ format: true })).xml };
    }, xml);
    await writeFile(`${root}/diagrams/${entry.key}.bpmn`, rendered.xml);
    if (screenshots) {
      await writeFile(`${artifacts}/${entry.key}.svg`, rendered.svg);
      await page.screenshot({ path: `${artifacts}/${entry.key}.png` });
    }
    await page.evaluate(() => window.lastViewer.destroy());
  }
  console.log(`Generated and rendered ${drawings.length} diagrams (${catalog.version}).`);
} finally { await browser.close(); }
