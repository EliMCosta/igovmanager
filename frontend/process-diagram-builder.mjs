import { layoutGraph } from './process-diagram-layout.mjs';

// Shared by the offline catalog command and the read-only template viewer.
// Graph semantics are supplied by the caller. Layout never adds workflow steps or dependencies.
export const elementId = node => node.element_id || `${node.type.endsWith('Task') ? 'Activity' : node.type.endsWith('Gateway') ? 'Gateway' : 'Event'}_${node.id}`;
const escape = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&apos;');

export function resolveCatalogGraph(entry, entries) {
  const byKey = new Map(entries.map(row => [row.key, row]));
  const description = entry.level === 'ACTIVITY' ? entries.filter(row => row.parent === entry.key).map(task => task.instructions).join(' ') : entry.description;
  return { ...entry, description, called_graphs: entry.level === 'PROCESS' ? entries.filter(row => row.parent === entry.key && row.level === 'ACTIVITY').map(row => resolveCatalogGraph(row, entries)) : [], nodes: entry.nodes.map(node => {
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

const supported = /^(userTask|serviceTask|manualTask|scriptTask|sendTask|receiveTask|businessRuleTask|startEvent|endEvent|intermediateCatchEvent|exclusiveGateway|parallelGateway|inclusiveGateway|eventBasedGateway)$/;

function processXml(graph, prefix = '') {
  const { nodes, flows } = graph, byId = new Map(nodes.map(n => [n.id, n]));
  const id = node => prefix + elementId(node);
  const flowId = i => `${prefix}Flow_${i + 1}`;
  const refs = (node, attribute, tag) => flows.flatMap((f, i) => f[attribute] === node.id ? [`<bpmn:${tag}>${escape(flowId(i))}</bpmn:${tag}>`] : []).join('');
  const actors = [...new Set(nodes.filter(n => !n.type.endsWith('Event')).concat(nodes).map(n => n.actor))];
  const lanes = actors.map((actor, i) => `<bpmn:lane id="${prefix}Lane_${i}" name="${escape(actor)}">${nodes.filter(n => n.actor === actor).map(n => `<bpmn:flowNodeRef>${escape(id(n))}</bpmn:flowNodeRef>`).join('')}</bpmn:lane>`).join('');
  const serializedNodes = nodes.map(node => {
    if (!supported.test(node.type)) throw new Error(`Unsupported BPMN type: ${node.type}`);
    const type = node.call_target ? 'callActivity' : node.type;
    let event = '';
    if (node.timer) {
      const fields = Object.entries(node.timer);
      if (fields.length !== 1 || !['timeDate', 'timeCycle', 'timeDuration'].includes(fields[0][0])) throw new Error(`Invalid timer on ${node.id}`);
      const [field, value] = fields[0];
      event = `<bpmn:timerEventDefinition id="${escape(prefix + 'Timer_' + node.id)}"><bpmn:${field}>${escape(value)}</bpmn:${field}></bpmn:timerEventDefinition>`;
    } else if (node.event_kind === 'message') event = `<bpmn:messageEventDefinition id="${escape(prefix + 'Message_' + node.id)}"/>`;
    // A documentary condition: the trigger as stated, not an executable guard.
    else if (node.event_kind === 'conditional') event = `<bpmn:conditionalEventDefinition id="${escape(prefix + 'Condition_' + node.id)}"><bpmn:condition xsi:type="bpmn:tFormalExpression">${escape(node.name)}</bpmn:condition></bpmn:conditionalEventDefinition>`;
    const metadata = node.duration_days ? `\n${node.code} · ${node.duration_label}` : '';
    return `<bpmn:${type} id="${escape(id(node))}"${node.name ? ` name="${escape(node.name)}"` : ''}${node.call_target ? ` calledElement="Process_${escape(node.call_target)}"` : ''}><bpmn:documentation>${escape((node.documentation || node.name) + metadata)}</bpmn:documentation>${refs(node, 'target', 'incoming')}${refs(node, 'source', 'outgoing')}${event}</bpmn:${type}>`;
  }).join('');
  const serializedFlows = flows.map((f, i) => {
    const source = byId.get(f.source);
    // A documentary Expression makes the selection explicit without inventing executable domain guards.
    const diverging = ['exclusiveGateway', 'inclusiveGateway'].includes(source.type) && flows.filter(o => o.source === f.source).length > 1;
    const condition = f.condition || (diverging ? `${source.name} — ${f.label}` : '');
    return `<bpmn:sequenceFlow id="${escape(flowId(i))}" sourceRef="${escape(id(source))}" targetRef="${escape(id(byId.get(f.target)))}"${f.label ? ` name="${escape(f.label)}"` : ''}>${condition ? `<bpmn:conditionExpression xsi:type="bpmn:tExpression">${escape(condition)}</bpmn:conditionExpression>` : ''}</bpmn:sequenceFlow>`;
  }).join('');
  const notes = (graph.annotations || []).map((text, i) => `<bpmn:textAnnotation id="${prefix}Note_${i + 1}"><bpmn:text>${escape(text)}</bpmn:text></bpmn:textAnnotation>`).join('');
  return `<bpmn:process id="Process_${escape(graph.key)}" isExecutable="false"><bpmn:documentation>${escape(graph.description || '')}</bpmn:documentation><bpmn:laneSet id="${prefix}LaneSet">${lanes}</bpmn:laneSet>${serializedNodes}${serializedFlows}${notes}</bpmn:process>`;
}

function collaborationXml(graph, prefix = '') {
  return `<bpmn:collaboration id="${prefix}Collaboration_${escape(graph.key)}"><bpmn:participant id="${prefix}Pool" name="${escape(graph.name)}" processRef="Process_${escape(graph.key)}"/></bpmn:collaboration>`;
}

function diagramXml(graph, prefix = '') {
  const { nodes, flows } = graph;
  const layout = layoutGraph(graph);
  const { actors, boxes, laneBounds, nodeLabels, routes, labels, width, height } = layout;
  const bounds = b => `<dc:Bounds x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}"/>`;
  const laneDi = actors.map((actor, i) => `<bpmndi:BPMNShape id="${prefix}Lane_${i}_di" bpmnElement="${prefix}Lane_${i}" isHorizontal="true">${bounds(laneBounds.get(actor))}</bpmndi:BPMNShape>`).join('');
  const shapes = nodes.map(node => {
    const id = escape(prefix + elementId(node)), label = nodeLabels.get(node.id);
    return `<bpmndi:BPMNShape id="${id}_di" bpmnElement="${id}"${node.call_target ? ' isExpanded="false"' : ''}>${bounds(boxes.get(node.id))}${label ? `<bpmndi:BPMNLabel>${bounds(label)}</bpmndi:BPMNLabel>` : ''}</bpmndi:BPMNShape>`;
  }).join('');
  const edges = flows.map((flow, i) => `<bpmndi:BPMNEdge id="${prefix}Flow_${i + 1}_di" bpmnElement="${prefix}Flow_${i + 1}">${routes[i].map(([x, y]) => `<di:waypoint x="${x}" y="${y}"/>`).join('')}${labels.has(i) ? `<bpmndi:BPMNLabel>${bounds(labels.get(i))}</bpmndi:BPMNLabel>` : ''}</bpmndi:BPMNEdge>`).join('');
  const noteShapes = (graph.annotations || []).map((text, i) => `<bpmndi:BPMNShape id="${prefix}Note_${i + 1}_di" bpmnElement="${prefix}Note_${i + 1}">${bounds({ x: 100, y: height + 100 + i * 100, w: Math.min(width - 100, 720), h: 80 })}</bpmndi:BPMNShape>`).join('');
  return `<bpmndi:BPMNDiagram id="${prefix}Diagram"><bpmndi:BPMNPlane id="${prefix}Plane" bpmnElement="${prefix}Collaboration_${escape(graph.key)}"><bpmndi:BPMNShape id="${prefix}Pool_di" bpmnElement="${prefix}Pool" isHorizontal="true">${bounds({ x: 40, y: 40, w: width, h: height })}</bpmndi:BPMNShape>${laneDi}${shapes}${edges}${noteShapes}</bpmndi:BPMNPlane></bpmndi:BPMNDiagram>`;
}

export function graphToBpmn(graph) {
  const { nodes, flows } = graph;
  if (!nodes?.length) throw new Error('The diagram has no nodes.');
  const byId = new Map(nodes.map(node => [node.id, node]));
  if (byId.size !== nodes.length || new Set(nodes.map(elementId)).size !== nodes.length) throw new Error('Duplicate diagram identifiers.');
  for (const flow of flows) if (!byId.has(flow.source) || !byId.has(flow.target)) throw new Error('Unknown diagram endpoint.');
  const key = escape(graph.key);
  const children = graph.called_graphs || [];
  // The export contains every called definition and its diagram. Subordinate IDs cannot collide.
  const dependencies = children.map(child => collaborationXml(child, `${child.key}__`) + processXml(child, `${child.key}__`)).join('');
  const diagrams = diagramXml(graph) + children.map(child => diagramXml(child, `${child.key}__`)).join('');
  return `<?xml version="1.0" encoding="UTF-8"?>\n<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" xmlns:di="http://www.omg.org/spec/DD/20100524/DI" id="Definitions_${key}" targetNamespace="https://govtic.org/process-reference">${collaborationXml(graph)}${processXml(graph)}${dependencies}${diagrams}</bpmn:definitions>\n`;
}
