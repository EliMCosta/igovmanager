// Shared by the offline catalog command and the read-only template viewer.
// Graph semantics are supplied by the caller. Layout never adds workflow steps or dependencies.
export const elementId = node => node.element_id || `${node.type.endsWith('Task') ? 'Activity' : node.type.endsWith('Gateway') ? 'Gateway' : 'Event'}_${node.id}`;
const escape = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&apos;');

export function resolveCatalogGraph(entry, entries) {
  const byKey = new Map(entries.map(row => [row.key, row]));
  const description = entry.level === 'ACTIVITY' ? entries.filter(row => row.parent === entry.key).map(task => task.instructions).join(' ') : entry.description;
  return { ...entry, description, nodes: entry.nodes.map(node => {
    if (node.task_key) {
      const task = byKey.get(node.task_key);
      if (!task || task.parent !== entry.key) throw new Error(`Invalid task reference: ${node.task_key}`);
      return { ...node, name: task.name, actor: task.actor, type: task.bpmn_type,
        element_id: task.element_id, documentation: task.instructions };
    }
    if (entry.level === 'PROCESS' && node.type.endsWith('Task')) {
      const activity = byKey.get(`${entry.key}-${node.id}`);
      if (!activity) throw new Error(`Missing activity: ${entry.key}-${node.id}`);
      return { ...node, name: activity.name, documentation: entries.filter(task => task.parent === activity.key).map(task => task.instructions).join(' '), call_target: activity.key };
    }
    return node;
  }) };
}

export function graphToBpmn(graph) {
  const { nodes, flows } = graph;
  if (!nodes?.length) throw new Error('The diagram has no nodes.');
  const byId = new Map(nodes.map(node => [node.id, node]));
  if (byId.size !== nodes.length || new Set(nodes.map(elementId)).size !== nodes.length) throw new Error('Duplicate diagram identifiers.');
  for (const flow of flows) if (!byId.has(flow.source) || !byId.has(flow.target)) throw new Error('Unknown diagram endpoint.');
  // Reverse postorder keeps dependencies forward, except explicitly modeled return paths.
  const visited = new Set(), ordered = [];
  const visit = id => {
    if (visited.has(id)) return;
    visited.add(id);
    for (const edge of flows.filter(edge => edge.source === id).reverse()) visit(edge.target);
    ordered.push(byId.get(id));
  };
  for (const node of nodes.filter(node => node.type === 'startEvent')) visit(node.id);
  for (const node of nodes) visit(node.id);
  ordered.reverse();
  const actors = [...new Set(ordered.map(node => node.actor))];
  // Reserve independent routing tracks above and below work, including returns across lanes.
  const tracks = new Map(), trackCounts = actors.map(() => 0);
  for (const [i, flow] of flows.entries()) {
    const source = byId.get(flow.source), target = byId.get(flow.target);
    if (source.actor === target.actor && ordered.indexOf(target) - ordered.indexOf(source) === 1) continue;
    const lane = Math.min(actors.indexOf(source.actor), actors.indexOf(target.actor));
    tracks.set(i, { lane, offset: trackCounts[lane] });
    trackCounts[lane] += flow.label ? 36 : 14;
  }
  const laneHeight = Math.max(280, 180 + Math.max(...trackCounts));
  const width = 240 + nodes.length * 210, height = actors.length * laneHeight;
  const boxes = new Map(ordered.map((node, index) => {
    const task = node.type.endsWith('Task');
    return [node.id, { x: 145 + index * 210, y: 40 + actors.indexOf(node.actor) * laneHeight + laneHeight - 90,
      w: task ? 158 : node.type.endsWith('Gateway') ? 50 : 36, h: task ? 88 : node.type.endsWith('Gateway') ? 50 : 36 }];
  }));
  const incoming = id => flows.flatMap((f, i) => f.target === id ? [`<bpmn:incoming>Flow_${i + 1}</bpmn:incoming>`] : []).join('');
  const outgoing = id => flows.flatMap((f, i) => f.source === id ? [`<bpmn:outgoing>Flow_${i + 1}</bpmn:outgoing>`] : []).join('');
  const lanes = actors.map((actor, i) => `<bpmn:lane id="Lane_${i}" name="${escape(actor)}">${nodes.filter(n => n.actor === actor).map(n => `<bpmn:flowNodeRef>${escape(elementId(n))}</bpmn:flowNodeRef>`).join('')}</bpmn:lane>`).join('');
  const nodeXml = nodes.map(node => {
    const type = node.call_target ? 'callActivity' : node.type;
    if (!/^(userTask|serviceTask|manualTask|scriptTask|sendTask|receiveTask|businessRuleTask|startEvent|endEvent|exclusiveGateway|parallelGateway|inclusiveGateway)$/.test(node.type)) throw new Error(`Unsupported BPMN type: ${node.type}`);
    const metadata = node.duration_days ? `\n${node.code} · ${node.duration_label}` : '';
    return `<bpmn:${type} id="${escape(elementId(node))}" name="${escape(node.name)}"${node.call_target ? ` calledElement="Process_${escape(node.call_target)}"` : ''}><bpmn:documentation>${escape((node.documentation || node.name) + metadata)}</bpmn:documentation>${incoming(node.id)}${outgoing(node.id)}</bpmn:${type}>`;
  }).join('');
  const sequenceXml = flows.map((flow, i) => `<bpmn:sequenceFlow id="Flow_${i + 1}" sourceRef="${escape(elementId(byId.get(flow.source)))}" targetRef="${escape(elementId(byId.get(flow.target)))}"${flow.label ? ` name="${escape(flow.label)}"` : ''}/>`).join('');
  const laneDi = actors.map((actor, i) => `<bpmndi:BPMNShape id="Lane_${i}_di" bpmnElement="Lane_${i}" isHorizontal="true"><dc:Bounds x="70" y="${40 + i * laneHeight}" width="${width - 30}" height="${laneHeight}"/></bpmndi:BPMNShape>`).join('');
  const shapes = nodes.map(node => {
    const b = boxes.get(node.id), id = escape(elementId(node));
    const label = !node.type.endsWith('Task') && node.name ? `<bpmndi:BPMNLabel><dc:Bounds x="${b.x - 55}" y="${b.y + b.h / 2 + 12}" width="110" height="42"/></bpmndi:BPMNLabel>` : '';
    return `<bpmndi:BPMNShape id="${id}_di" bpmnElement="${id}"${node.call_target ? ' isExpanded="false"' : ''}><dc:Bounds x="${b.x - b.w / 2}" y="${b.y - b.h / 2}" width="${b.w}" height="${b.h}"/>${label}</bpmndi:BPMNShape>`;
  }).join('');
  const edges = flows.map((flow, i) => {
    const a = boxes.get(flow.source), b = boxes.get(flow.target);
    const straight = b.x - a.x === 210 && a.y === b.y;
    const routing = tracks.get(i);
    const track = routing ? 40 + routing.lane * laneHeight + 40 + routing.offset : a.y;
    // Keep entry and exit ports distinct. Sharing a top port hides the direction of
    // cross-lane and return paths beneath the incoming edge.
    const exitX = a.x + a.w / 2 + 16, entryX = b.x - b.w / 2 - 16;
    const points = straight ? [[a.x + a.w / 2, a.y], [b.x - b.w / 2, b.y]]
      : [[a.x + a.w / 2, a.y], [exitX, a.y], [exitX, track], [entryX, track], [entryX, b.y], [b.x - b.w / 2, b.y]];
    const labelWidth = Math.min(170, Math.max(60, (flow.label || '').length * 7));
    const label = flow.label ? `<bpmndi:BPMNLabel><dc:Bounds x="${(a.x + b.x) / 2 - labelWidth / 2}" y="${straight ? a.y - 74 : track - 30}" width="${labelWidth}" height="26"/></bpmndi:BPMNLabel>` : '';
    return `<bpmndi:BPMNEdge id="Flow_${i + 1}_di" bpmnElement="Flow_${i + 1}">${points.map(([x, y]) => `<di:waypoint x="${x}" y="${y}"/>`).join('')}${label}</bpmndi:BPMNEdge>`;
  }).join('');
  const key = escape(graph.key);
  return `<?xml version="1.0" encoding="UTF-8"?>\n<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" xmlns:di="http://www.omg.org/spec/DD/20100524/DI" id="Definitions_${key}" targetNamespace="https://govtic.org/process-reference"><bpmn:collaboration id="Collaboration_${key}"><bpmn:participant id="Pool" name="${escape(graph.name)}" processRef="Process_${key}"/></bpmn:collaboration><bpmn:process id="Process_${key}" isExecutable="false"><bpmn:documentation>${escape(graph.description)}</bpmn:documentation><bpmn:laneSet id="LaneSet">${lanes}</bpmn:laneSet>${nodeXml}${sequenceXml}</bpmn:process><bpmndi:BPMNDiagram id="Diagram"><bpmndi:BPMNPlane id="Plane" bpmnElement="Collaboration_${key}"><bpmndi:BPMNShape id="Pool_di" bpmnElement="Pool" isHorizontal="true"><dc:Bounds x="40" y="40" width="${width}" height="${height}"/></bpmndi:BPMNShape>${laneDi}${shapes}${edges}</bpmndi:BPMNPlane></bpmndi:BPMNDiagram></bpmn:definitions>\n`;
}
