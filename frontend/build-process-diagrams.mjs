// Rebuild the checked-in BPMN artifacts with the same bpmn-js Modeler used by GovTIC.
// No application/database is needed. Run from the repository root.
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { build } from 'esbuild';
import { chromium } from '@playwright/test';

const root = 'governance/process_reference';
const catalog = JSON.parse(await readFile(`${root}/catalog.json`, 'utf8'));
const screenshots = process.argv.includes('--screenshots');
const activities = catalog.entries.filter(entry => entry.level === 'ACTIVITY');
const subprocesses = activities.flatMap(entry => {
  const tasks = catalog.entries.filter(child => child.parent === entry.key);
  if (tasks.length < 2) return [];
  const nodes = [
    { id: 'start', type: 'startEvent', actor: entry.actor, name: 'Activity ready' },
    ...tasks.map((task, index) => ({ id: `task_${index + 1}`, type: 'userTask', actor: entry.actor,
      name: task.name.length > 80 ? task.name.split(' ').slice(0, 10).join(' ') + '…' : task.name, tasks: [task.description] })),
    { id: 'end', type: 'endEvent', actor: entry.actor, name: 'Activity completed' },
  ];
  return [{ ...entry, nodes, flows: nodes.slice(1).map((node, index) => ({ source: nodes[index].id, target: node.id, label: '' })) }];
});
const subprocessKeys = new Set(subprocesses.map(entry => entry.key));
const drawings = [...catalog.entries.filter(entry => entry.level === 'PROCESS'), ...subprocesses];
const bundle = await build({ stdin: { contents: `import Modeler from 'bpmn-js/lib/Modeler'; window.Modeler = Modeler;`, resolveDir: resolve('.') }, bundle: true, write: false, format: 'iife' });
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  await page.setContent('<div id="canvas" style="width:1600px;height:1000px"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await mkdir(`${root}/diagrams`, { recursive: true });
  if (screenshots) await mkdir('artifacts/tests/process-reference/diagrams', { recursive: true });
  for (const original of drawings) {
    const entry = { ...original, nodes: original.nodes.map(node => ({ ...node,
      subprocess: subprocessKeys.has(`${original.key}-${node.id}`) ? `Process_${original.key}-${node.id}` : null,
    })) };
    const result = await page.evaluate(async entry => {
      const escape = value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      const actors = [...new Set(entry.nodes.map(node => node.actor))];
      const laneHeight = 280, width = 180 + entry.nodes.length * 185;
      const height = actors.length * laneHeight;
      const lanes = actors.map((actor, i) => `<bpmn:lane id="Lane_${i}" name="${escape(actor)}"/>`).join('');
      const laneDI = actors.map((_, i) => `<bpmndi:BPMNShape id="Lane_${i}_di" bpmnElement="Lane_${i}" isHorizontal="true"><dc:Bounds x="70" y="${40 + i * laneHeight}" width="${width - 30}" height="${laneHeight}"/></bpmndi:BPMNShape>`).join('');
      const modeler = new window.Modeler({ container: '#canvas' });
      try {
        await modeler.importXML(`<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" id="Definitions_${entry.key}" targetNamespace="https://govtic.org/process-reference">
<bpmn:collaboration id="Collaboration_${entry.key}"><bpmn:participant id="Pool" name="${escape(entry.name)}" processRef="Process_${entry.key}"/></bpmn:collaboration>
<bpmn:process id="Process_${entry.key}" isExecutable="false"><bpmn:documentation>${escape(entry.description)}</bpmn:documentation><bpmn:laneSet id="LaneSet">${lanes}</bpmn:laneSet></bpmn:process>
<bpmndi:BPMNDiagram id="Diagram"><bpmndi:BPMNPlane id="Plane" bpmnElement="Collaboration_${entry.key}"><bpmndi:BPMNShape id="Pool_di" bpmnElement="Pool" isHorizontal="true"><dc:Bounds x="40" y="40" width="${width}" height="${height}"/></bpmndi:BPMNShape>${laneDI}</bpmndi:BPMNPlane></bpmndi:BPMNDiagram></bpmn:definitions>`);
        const modeling = modeler.get('modeling'), registry = modeler.get('elementRegistry');
        const moddle = modeler.get('moddle'), pool = registry.get('Pool'), shapes = {};
        for (const [i, node] of entry.nodes.entries()) {
          const task = node.type.endsWith('Task');
          const id = `${task ? 'Activity' : node.type === 'exclusiveGateway' ? 'Gateway' : 'Event'}_${node.id}`;
          const shape = modeling.createShape({ type: node.subprocess ? 'bpmn:CallActivity' : `bpmn:${node.type[0].toUpperCase()}${node.type.slice(1)}`, ...(task ? { width: 142, height: 84 } : {}) },
            { x: 165 + i * 185, y: 40 + actors.indexOf(node.actor) * laneHeight + 130 }, pool);
          modeling.updateProperties(shape, { id, name: node.name, ...(node.subprocess ? { calledElement: node.subprocess } : {}),
            documentation: [moddle.create('bpmn:Documentation', { text: (node.tasks || [node.name]).join('\n') })] });
          modeling.updateModdleProperties(shape, shape.di, { id: `${id}_di` });
          shapes[node.id] = shape;
        }
        const tracks = {};
        for (const [i, flow] of entry.flows.entries()) {
          const source = shapes[flow.source], target = shapes[flow.target];
          const connection = modeling.connect(source, target, { type: 'bpmn:SequenceFlow' });
          modeling.updateProperties(connection, { id: `Flow_${i + 1}`, name: flow.label || undefined });
          modeling.updateModdleProperties(connection, connection.di, { id: `Flow_${i + 1}_di` });
          // Branches that skip columns must bypass intervening work, not cross its labels.
          const backward = target.x < source.x;
          const skip = Math.abs((target.x + target.width / 2) - (source.x + source.width / 2)) > 190;
          if (backward || skip) {
            const lane = Math.floor((source.y - 40) / laneHeight);
            const trackKey = `${lane}-${backward}`;
            const track = tracks[trackKey] || 0;
            tracks[trackKey] = track + 1;
            const y = 40 + lane * laneHeight + (backward ? 230 + (track % 3) * 16 : 26 + (track % 3) * 26);
            const targetY = y < target.y ? target.y : target.y + target.height;
            modeling.updateWaypoints(connection, [
              { x: source.x + source.width / 2, y: backward ? source.y + source.height : source.y },
              { x: source.x + source.width / 2, y },
              { x: target.x + target.width / 2, y },
              { x: target.x + target.width / 2, y: targetY },
            ]);
          }
        }
        // Position labels last: creating later connections can otherwise relocate earlier labels.
        const placeLabel = (element, text, bounds) => {
          modeling.updateLabel(element, text, bounds);
          // bpmn-js anchors resized labels to their former bottom edge. Move explicitly
          // after measuring the text so the requested position is preserved in the DI.
          const label = element.label;
          modeling.moveShape(label, { x: bounds.x - label.x, y: bounds.y - label.y });
        };
        for (const node of entry.nodes.filter(node => node.type === 'exclusiveGateway')) {
          const shape = shapes[node.id];
          placeLabel(shape, node.name, { x: shape.x + shape.width / 2 + 12, y: shape.y + shape.height + 24, width: 130, height: 36 });
        }
        for (const [i, flow] of entry.flows.entries()) {
          if (flow.label) {
            const connection = registry.get(`Flow_${i + 1}`);
            const segments = connection.waypoints.slice(1).map((point, j) => [connection.waypoints[j], point]);
            const horizontal = segments.filter(([a, b]) => a.y === b.y).sort((a, b) => Math.abs(b[1].x - b[0].x) - Math.abs(a[1].x - a[0].x))[0];
            const [a, b] = horizontal || segments[0];
            const labelWidth = Math.max(80, flow.label.length * 7);
            placeLabel(connection, flow.label, {
              x: (a.x + b.x) / 2 - labelWidth / 2, y: (a.y + b.y) / 2 - 24, width: labelWidth, height: 20,
            });
          }
        }
        const { xml } = await modeler.saveXML({ format: true });
        const { warnings } = await modeler.importXML(xml);
        if (warnings.length) throw new Error(warnings.map(warning => warning.message).join('; '));
        for (const shape of modeler.get('elementRegistry').filter(element => element.type === 'bpmn:ExclusiveGateway')) {
          const label = shape.label;
          if (label.x < shape.x + shape.width && label.x + label.width > shape.x && label.y < shape.y + shape.height && label.y + label.height > shape.y) {
            throw new Error(`Gateway label overlaps ${shape.id}`);
          }
        }
        // Exporting SVG exercises the actual renderer for every checked-in model.
        const { svg } = await modeler.saveSVG();
        modeler.get('canvas').zoom('fit-viewport');
        return { xml, shapes: registry.filter(element => !element.labelTarget).length, svgLength: svg.length };
      } finally { window.lastModeler = modeler; }
    }, entry);
    await writeFile(`${root}/diagrams/${entry.key}.bpmn`, result.xml);
    if (screenshots) await page.screenshot({ path: `artifacts/tests/process-reference/diagrams/${entry.key}.png` });
    await page.evaluate(() => window.lastModeler.destroy());
    console.log(`${entry.key}: ${result.shapes} elements, rendered SVG ${result.svgLength} bytes`);
  }
} finally { await browser.close(); }
