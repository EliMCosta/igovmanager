// Offline generation gates use the rendered bounds, including bpmn-js text wrapping.
const rectangle = e => ({ x: e.x, y: e.y, w: e.width, h: e.height });
const overlap = (a, b) => Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x) > 1 && Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y) > 1;
const through = (a, b, r) => Math.abs(a.y - b.y) < 0.01
  ? a.y > r.y + 1 && a.y < r.y + r.h - 1 && Math.min(Math.max(a.x, b.x), r.x + r.w - 1) > Math.max(Math.min(a.x, b.x), r.x + 1)
  : Math.abs(a.x - b.x) < 0.01 && a.x > r.x + 1 && a.x < r.x + r.w - 1 && Math.min(Math.max(a.y, b.y), r.y + r.h - 1) > Math.max(Math.min(a.y, b.y), r.y + 1);

export function inspectDiagram(registry) {
  const elements = registry.getAll();
  const nodes = elements.filter(e => !e.labelTarget && e.width && e.height && !['bpmn:Lane', 'bpmn:Participant'].includes(e.type));
  const labels = elements.filter(e => e.labelTarget);
  const edges = elements.filter(e => e.waypoints && e.type === 'bpmn:SequenceFlow');
  const issues = { nodeOverlap: [], labelNode: [], labelLabel: [], edgeNode: [], edgeLabel: [], edgeShared: [], edgeCross: [] };
  for (const [i, a] of nodes.entries()) for (const b of nodes.slice(i + 1)) if (overlap(rectangle(a), rectangle(b))) issues.nodeOverlap.push([a.id, b.id]);
  for (const a of labels) {
    for (const b of nodes) if (overlap(rectangle(a), rectangle(b))) issues.labelNode.push([a.id, b.id]);
    for (const b of labels) if (a.id < b.id && overlap(rectangle(a), rectangle(b))) issues.labelLabel.push([a.id, b.id]);
  }
  for (const edge of edges) {
    const parts = edge.waypoints.slice(1).map((p, i) => [edge.waypoints[i], p]);
    const endpoints = [edge.source.id, edge.target.id];
    for (const n of nodes) if (!endpoints.includes(n.id) && parts.some(([a, b]) => through(a, b, rectangle(n)))) issues.edgeNode.push([edge.id, n.id]);
    for (const n of labels) if (parts.some(([a, b]) => through(a, b, rectangle(n)))) issues.edgeLabel.push([edge.id, n.id]);
  }
  for (const [i, e] of edges.entries()) for (const f of edges.slice(i + 1)) {
    let cross = false, shared = false;
    for (let j = 1; j < e.waypoints.length; j++) for (let k = 1; k < f.waypoints.length; k++) {
      const [a, b, c, d] = [e.waypoints[j - 1], e.waypoints[j], f.waypoints[k - 1], f.waypoints[k]];
      const eh = Math.abs(a.y - b.y) < .01, fh = Math.abs(c.y - d.y) < .01;
      if (eh !== fh) {
        const [h1, h2, v1, v2] = eh ? [a, b, c, d] : [c, d, a, b];
        if (Math.min(h1.x, h2.x) + 1 < v1.x && v1.x < Math.max(h1.x, h2.x) - 1 && Math.min(v1.y, v2.y) + 1 < h1.y && h1.y < Math.max(v1.y, v2.y) - 1) cross = true;
      } else if (eh && Math.abs(a.y - c.y) < .01) {
        if (Math.min(Math.max(a.x, b.x), Math.max(c.x, d.x)) - Math.max(Math.min(a.x, b.x), Math.min(c.x, d.x)) > 17) shared = true;
      } else if (!eh && Math.abs(a.x - c.x) < .01) {
        if (Math.min(Math.max(a.y, b.y), Math.max(c.y, d.y)) - Math.max(Math.min(a.y, b.y), Math.min(c.y, d.y)) > 17) shared = true;
      }
    }
    if (cross) issues.edgeCross.push([e.id, f.id]); if (shared) issues.edgeShared.push([e.id, f.id]);
  }
  const pool = elements.find(e => e.type === 'bpmn:Participant');
  return { ...issues, width: pool?.width, height: pool?.height };
}

export function requireClearDiagram(metrics) {
  for (const type of ['nodeOverlap', 'labelNode', 'labelLabel', 'edgeNode', 'edgeLabel']) if (metrics[type].length) throw new Error(`${type}: ${JSON.stringify(metrics[type])}`);
}
