// Compact lanes and obstacle-aware orthogonal routing. Coordinates only: no workflow changes.
const STEP = 20;
const overlap = (a, b, margin = 0) => a.x < b.x + b.w + margin && a.x + a.w + margin > b.x
  && a.y < b.y + b.h + margin && a.y + a.h + margin > b.y;
const intersects = (a, b, r, margin = 0) => a[1] === b[1]
  ? a[1] > r.y - margin && a[1] < r.y + r.h + margin && Math.max(a[0], b[0]) > r.x - margin && Math.min(a[0], b[0]) < r.x + r.w + margin
  : a[0] > r.x - margin && a[0] < r.x + r.w + margin && Math.max(a[1], b[1]) > r.y - margin && Math.min(a[1], b[1]) < r.y + r.h + margin;
const edgeKey = (a, b) => a < b ? `${a}:${b}` : `${b}:${a}`;

class Heap {
  items = [];
  push(value) { const a = this.items; a.push(value); let i = a.length - 1; while (i) { const p = (i - 1) >> 1; if (a[p].score <= value.score) break; a[i] = a[p]; i = p; } a[i] = value; }
  pop() { const a = this.items, first = a[0], last = a.pop(); if (a.length) { let i = 0; while (i * 2 + 1 < a.length) { let c = i * 2 + 1; if (c + 1 < a.length && a[c + 1].score < a[c].score) c++; if (a[c].score >= last.score) break; a[i] = a[c]; i = c; } a[i] = last; } return first; }
}

function computeLayout(graph, crossingPenalty, spatialOrder, room) {
  const { nodes, flows } = graph;
  const byId = new Map(nodes.map(n => [n.id, n]));
  const outgoing = new Map(nodes.map(n => [n.id, []]));
  const incoming = new Map(nodes.map(n => [n.id, []]));
  flows.forEach((f, i) => { outgoing.get(f.source).push(i); incoming.get(f.target).push(i); });
  const visited = new Set(), active = new Set(), back = new Set(), post = [];
  const visit = id => {
    if (visited.has(id)) return;
    visited.add(id); active.add(id);
    for (const i of outgoing.get(id)) { const target = flows[i].target; if (active.has(target)) back.add(i); else visit(target); }
    active.delete(id); post.push(id);
  };
  nodes.filter(n => n.type === 'startEvent').forEach(n => visit(n.id)); nodes.forEach(n => visit(n.id));
  const rank = new Map(nodes.map(n => [n.id, 0]));
  for (const id of post.reverse()) for (const i of outgoing.get(id)) if (!back.has(i)) rank.set(flows[i].target, Math.max(rank.get(flows[i].target), rank.get(id) + 1));
  // Keep the catalog's reading order, including its first/main trigger; task actors first.
  const actors = [...new Set(nodes.filter(n => !n.type.endsWith('Event')).concat(nodes).map(n => n.actor))];
  // Terminal results, triggers, merges and single-entry splits align with their operation, not insertion order.
  // A merge (or start) follows its one successor; an end (or a split) its one predecessor. Gateways first, so events follow them.
  const anchor = n => {
    const forward = n.type === 'startEvent' || (n.type.endsWith('Gateway') && outgoing.get(n.id).length === 1 && incoming.get(n.id).length > 1);
    const backward = n.type === 'endEvent' || (n.type.endsWith('Gateway') && incoming.get(n.id).length === 1);
    const indices = forward ? outgoing.get(n.id) : backward ? incoming.get(n.id) : [];
    const other = indices.length === 1 && byId.get(flows[indices[0]][forward ? 'target' : 'source']);
    return other && other.actor === n.actor ? other.id : null;
  };
  const isMerge = n => n.type.endsWith('Gateway') && outgoing.get(n.id).length === 1 && incoming.get(n.id).length > 1;
  let rows;
  for (let attempt = 0; ; attempt++) {
    rows = new Map(); const occupancy = new Map();
    for (const n of nodes) {
      const key = `${n.actor}:${rank.get(n.id)}`;
      const row = occupancy.get(key) || 0; rows.set(n.id, row); occupancy.set(key, row + 1);
    }
    for (const group of [nodes.filter(n => n.type.endsWith('Gateway')), nodes.filter(n => n.type.endsWith('Event'))]) {
      const align = group.filter(anchor);
      const wanted = new Map(align.map(n => [n.id, rows.get(anchor(n))]));
      align.forEach(n => rows.set(n.id, -1));
      for (const n of align.sort((a, b) => wanted.get(a.id) - wanted.get(b.id))) {
        const used = new Set(nodes.filter(other => other.id !== n.id && other.actor === n.actor && rank.get(other.id) === rank.get(n.id)).map(other => rows.get(other.id)));
        let row = wanted.get(n.id); while (used.has(row)) row++;
        rows.set(n.id, row);
      }
    }
    // A merge pushed off its operation's row would be entered by hooks: it gets a column of its own instead.
    const displaced = attempt < nodes.length && nodes.find(n => isMerge(n) && anchor(n) && rows.get(n.id) !== rows.get(anchor(n)) && rank.get(anchor(n)) > rank.get(n.id)
      && nodes.some(other => other !== n && rank.get(other.id) === rank.get(n.id)));
    if (!displaced) break;
    const r = rank.get(displaced.id);
    for (const n of nodes) if (rank.get(n.id) > r) rank.set(n.id, rank.get(n.id) + 1);
    rank.set(displaced.id, r + 1);
  }
  const laneBounds = new Map(); let y = 40;
  for (const actor of actors) {
    const count = Math.max(1, ...nodes.filter(n => n.actor === actor).map(n => rows.get(n.id) + 1));
    const h = count * 180 + 40 + (room.lanes.has(actor) ? 80 : 0);
    laneBounds.set(actor, { x: 70, y, h }); y += h;
  }
  // Columns holding only events and gateways are narrower than task columns.
  const isTask = n => n.type.endsWith('Task') || n.call_target;
  const columns = []; let x = 180;
  for (let r = 0; r <= Math.max(...rank.values()); r++) { columns.push(x); x += (nodes.some(n => rank.get(n.id) === r && isTask(n)) ? 300 : 240) + (room.columns.has(r) ? 120 : 0); }
  const boxes = new Map(nodes.map(n => {
    const w = isTask(n) ? 160 : 40, h = isTask(n) ? 80 : 40;
    return [n.id, { x: columns[rank.get(n.id)] - w / 2, y: laneBounds.get(n.actor).y + 100 + (room.lanes.has(n.actor) ? 40 : 0) + rows.get(n.id) * 180 - h / 2, w, h }];
  }));
  const width = columns.at(-1) + 180, height = y - 40;
  // A gateway branch to another row leaves (or a merge entry arrives) by the facing vertex: at most one flow per vertex.
  // The farthest branch takes the vertex, so nearer branches nest inside it instead of crossing it.
  const vertex = new Map();
  const centerY = id => boxes.get(id).y + boxes.get(id).h / 2;
  for (const n of nodes.filter(n => n.type.endsWith('Gateway'))) {
    const out = outgoing.get(n.id).map(i => [i, 'out', flows[i].target]), inc = incoming.get(n.id).map(i => [i, 'in', flows[i].source]);
    const candidates = out.length > 1 ? [...out, ...inc] : [...inc, ...out];
    for (const side of ['top', 'bottom']) {
      const facing = candidates.filter(([i, , other]) => side === 'top' ? centerY(other) < centerY(n.id) - 1 : centerY(other) > centerY(n.id) + 1);
      const group = facing.filter(([, direction]) => direction === facing[0]?.[1]);
      if (!group.length) continue;
      const [i, direction] = group.sort((a, b) => Math.abs(centerY(b[2]) - centerY(n.id)) - Math.abs(centerY(a[2]) - centerY(n.id)))[0];
      vertex.set(`${i}:${direction}`, side);
    }
  }
  for (const [key, side] of room.vertices) vertex.set(key, side);
  laneBounds.forEach(b => { b.w = width - 30; });
  const nodeLabels = new Map();
  for (const n of nodes) if (!n.type.endsWith('Task') && !n.call_target && n.name) {
    const b = boxes.get(n.id), below = [...vertex.entries()].some(([key, side]) => side === 'bottom' && flows[+key.split(':')[0]][key.endsWith('out') ? 'source' : 'target'] === n.id);
    // The label must not cover a used bottom vertex: it moves above, left of the top vertex.
    nodeLabels.set(n.id, below ? { x: b.x + b.w / 2 - 158, y: b.y - 52, w: 150, h: 48 } : { x: b.x + b.w / 2 - 75, y: b.y + b.h + 10, w: 150, h: 48 });
  }
  const obstacles = [...boxes.values(), ...nodeLabels.values()];
  const nx = Math.ceil((width + 40) / STEP), ny = Math.ceil((height + 80) / STEP);
  const blocked = new Set();
  for (const r of obstacles) for (let gx = Math.floor((r.x - 8) / STEP); gx <= Math.ceil((r.x + r.w + 8) / STEP); gx++) {
    for (let gy = Math.floor((r.y - 8) / STEP); gy <= Math.ceil((r.y + r.h + 8) / STEP); gy++) {
      if (gx * STEP > r.x - 8 && gx * STEP < r.x + r.w + 8 && gy * STEP > r.y - 8 && gy * STEP < r.y + r.h + 8) blocked.add(gy * nx + gx);
    }
  }
  for (const indices of outgoing.values()) indices.sort((a, b) => boxes.get(flows[a].target).y - boxes.get(flows[b].target).y || a - b);
  for (const indices of incoming.values()) indices.sort((a, b) => boxes.get(flows[a].source).y - boxes.get(flows[b].source).y || a - b);
  const usedEdges = new Set(), usedCells = new Set(), routes = [];
  const reservedStubs = new Map();
  // Directions 0 right, 1 down, 2 left, 3 up, 4 none. Reversing counts as two bends.
  const turn = (a, b) => a === 4 || b === 4 || a === b ? 0 : (a + 2) % 4 === b ? 6 : 3;
  const heading = (p, q) => q[0] > p[0] ? 0 : q[1] > p[1] ? 1 : q[0] < p[0] ? 2 : q[1] < p[1] ? 3 : 4;
  // The port stubs fix the first and last heading: a turn right after or before a stub is a bend too.
  const search = (start, end, edgeIndex, startHeading = 4, endHeading = 4) => {
    const sid = start[1] / STEP * nx + start[0] / STEP, tid = end[1] / STEP * nx + end[0] / STEP;
    const heap = new Heap(), costs = new Map(), parents = new Map();
    const h = id => Math.abs(id % nx - tid % nx) + Math.abs(Math.floor(id / nx) - Math.floor(tid / nx));
    heap.push({ id: sid, direction: startHeading, score: h(sid), cost: 0 }); costs.set(sid * 5 + startHeading, 0);
    let final;
    while (heap.items.length) {
      const cur = heap.pop(), state = cur.id * 5 + cur.direction;
      if (costs.get(state) !== cur.cost) continue;
      if (cur.id === tid) { final = state; break; }
      const x = cur.id % nx, yy = Math.floor(cur.id / nx);
      for (const [dx, dy, direction] of [[1, 0, 0], [0, 1, 1], [-1, 0, 2], [0, -1, 3]]) {
        const xx = x + dx, yyy = yy + dy;
        if (xx < 5 || xx >= nx - 1 || yyy < 3 || yyy >= ny - 1) continue;
        const id = yyy * nx + xx;
        if (blocked.has(id) && id !== tid && id !== sid) continue;
        const nextState = id * 5 + direction;
        const cost = cur.cost + 1 + turn(cur.direction, direction) + (id === tid ? turn(direction, endHeading) : 0)
          + (usedEdges.has(edgeKey(cur.id, id)) ? 400 : 0) + (usedCells.has(id) ? crossingPenalty : 0)
          + ([...(reservedStubs.get(id) || [])].some(owner => owner !== edgeIndex) ? 500 : 0);
        if (cost >= (costs.get(nextState) ?? Infinity)) continue;
        costs.set(nextState, cost); parents.set(nextState, state);
        heap.push({ id, direction, cost, score: cost + h(id) });
      }
    }
    if (final === undefined) return null;
    const result = [];
    for (let state = final; state !== undefined; state = parents.get(state)) { const id = Math.floor(state / 5); result.push([id % nx * STEP, Math.floor(id / nx) * STEP]); }
    return { path: result.reverse(), cost: costs.get(final) };
  };
  const commit = path => { for (let i = 1; i < path.length; i++) { const a = path[i - 1], b = path[i]; const aa = a[1] / STEP * nx + a[0] / STEP, bb = b[1] / STEP * nx + b[0] / STEP; usedEdges.add(edgeKey(aa, bb)); usedCells.add(aa); usedCells.add(bb); } };
  const simplify = points => points.filter((p, i) => !i || i === points.length - 1 || !((points[i - 1][0] === p[0] && p[0] === points[i + 1][0]) || (points[i - 1][1] === p[1] && p[1] === points[i + 1][1])));
  // Separate fan-out/fan-in ports without changing a gateway's semantics.
  // On a gateway, a same-row flow uses the vertex itself and the others the edge facing their direction.
  const gatewayDelta = (id, indices, i, side) => {
    const other = f => flows[f][side === 'right' ? 'target' : 'source'], dy = f => centerY(other(f)) - centerY(id);
    if (Math.abs(dy(i)) < 1) {
      // Only one same-row flow takes the vertex; another (a loop around the row) takes an outer edge point.
      const backward = f => (boxes.get(other(f)).x < boxes.get(id).x) === (side === 'right');
      const k = indices.filter(f => Math.abs(dy(f)) < 1).sort((a, b) => backward(a) - backward(b) || a - b).indexOf(i);
      if (!k) return 0;
      // Beside a vertex another flow uses, the port takes the middle of the edge so the two ends stay apart.
      const sign = k % 2 ? -1 : 1, taken = [...vertex.entries()].some(([key, s]) => s === (sign < 0 ? 'top' : 'bottom') && flows[+key.split(':')[0]][key.endsWith('out') ? 'source' : 'target'] === id);
      return sign * Math.min(taken ? 9 : 19, [19, 19, 13, 13, 9, 9][Math.min(k, 6) - 1]);
    }
    const same = indices.filter(f => Math.sign(dy(f)) === Math.sign(dy(i))).sort((a, b) => Math.abs(dy(a)) - Math.abs(dy(b)));
    return Math.sign(dy(i)) * Math.min(16, 6 + 5 * same.indexOf(i));
  };
  const port = (id, indices, i, side) => {
    const b = boxes.get(id), n = byId.get(id), index = indices.indexOf(i);
    const delta = n.type.endsWith('Gateway') ? gatewayDelta(id, indices, i, side) : indices.length > 1 ? (index / (indices.length - 1) - 0.5) * 24 : 0;
    const cx = b.x + b.w / 2, cy = b.y + b.h / 2;
    const half = n.type.endsWith('Gateway') ? b.w / 2 - Math.abs(delta) : n.type.endsWith('Event') ? Math.sqrt((b.w / 2) ** 2 - delta ** 2) : b.w / 2;
    return [cx + (side === 'right' ? half : -half), cy + delta];
  };
  // An offset port reaches the grid on its own side of the node's centre line, never on that line.
  const snap = (y, cy) => (y > cy ? Math.ceil : y < cy ? Math.floor : Math.round)(y / STEP) * STEP;
  // At a gateway the outermost branch turns nearest the diamond and the same-row branch farthest, so stubs nest.
  const sideFlows = (indices, direction) => {
    const rest = indices.filter(j => !vertex.has(`${j}:${direction}`)), id = flows[rest[0]]?.[direction === 'out' ? 'source' : 'target'];
    if (!id || !byId.get(id).type.endsWith('Gateway')) return rest;
    const side = direction === 'out' ? 'right' : 'left', offset = j => Math.abs(gatewayDelta(id, rest, j, side)) || -1;
    return [...rest].sort((a, b) => offset(b) - offset(a));
  };
  const vertical = (b, side) => { const cx = b.x + b.w / 2; return side === 'top' ? [[cx, b.y], [cx, b.y - 20]] : [[cx, b.y + b.h], [cx, b.y + b.h + 20]]; };
  const endpoints = flows.map((f, i) => {
    const a = boxes.get(f.source), b = boxes.get(f.target);
    const exit = vertex.get(`${i}:out`), entry = vertex.get(`${i}:in`);
    const leaving = sideFlows(outgoing.get(f.source), 'out'), arriving = sideFlows(incoming.get(f.target), 'in');
    let from, start, to, end;
    if (exit) [from, start] = vertical(a, exit);
    else { from = port(f.source, leaving, i, 'right'); start = [Math.ceil((a.x + a.w + 20 + leaving.indexOf(i) * 20) / STEP) * STEP, snap(from[1], centerY(f.source))]; }
    if (entry) [to, end] = vertical(b, entry);
    else { to = port(f.target, arriving, i, 'left'); end = [Math.floor((b.x - 20 - arriving.indexOf(i) * 20) / STEP) * STEP, snap(to[1], centerY(f.target))]; }
    return { from, to, start, end };
  });
  // Labels keep 15 px from other flows' ports; their own flow's ports may sit next to them.
  let stubs = endpoints.flatMap(({from, to, start, end}, owner) => [[from, [start[0], from[1]], owner], [[start[0], from[1]], start, owner], [end, [end[0], to[1]], owner], [[end[0], to[1]], to, owner]]);
  for (const [i, e] of endpoints.entries()) {
    const parts = [[e.from, [e.start[0], e.from[1]]], [[e.start[0], e.from[1]], e.start], [e.end, [e.end[0], e.to[1]]], [[e.end[0], e.to[1]], e.to]];
    for (const [a, b] of parts) {
      const count = Math.max(1, Math.ceil((Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1])) / STEP));
      for (let j = 0; j <= count; j++) {
        const id = Math.round((a[1] + (b[1] - a[1]) * j / count) / STEP) * nx + Math.round((a[0] + (b[0] - a[0]) * j / count) / STEP);
        if (!reservedStubs.has(id)) reservedStubs.set(id, new Set());
        reservedStubs.get(id).add(i);
      }
    }
  }
  const labels = new Map(), ambiguous = [], unplaced = [];
  // A flow label right under an unnamed merge or event would read as that node's name.
  const nameSlots = nodes.filter(n => !n.name && !isTask(n)).map(n => { const b = boxes.get(n.id); return { x: b.x - 25, y: b.y + b.h, w: 90, h: 40 }; });
  const placeLabel = (i, f) => {
    // bpmn-js wraps external labels at 90 px in 13.2 px lines. The caller may pass measured [width, lines] per label,
    // the largest over every language shown; otherwise words can break a line early, so count one spare line when wrapping.
    const [measured, lines] = graph.label_sizes?.[f.label] || [f.label.length * 6, f.label.length * 6 > 90 ? Math.ceil(f.label.length * 6 / 90) + 1 : 1];
    const w = Math.min(90, Math.max(40, Math.ceil(measured))), h = Math.ceil(lines * 13.2) + 4;
    const allSegments = routes.flatMap(points => points.slice(1).map((b, j) => [points[j], b]));
    const segments = routes[i].slice(1).map((b, j) => [routes[i][j], b]).sort((a, b) => (Math.abs(b[1][0] - b[0][0]) + Math.abs(b[1][1] - b[0][1])) - (Math.abs(a[1][0] - a[0][0]) + Math.abs(a[1][1] - a[0][1])));
    // A label must read as its own flow's: off lane borders and nearer to its flow than to any other.
    const borders = [...laneBounds.values()].flatMap(b => [b.y, b.y + b.h]);
    const gap = (r, [p, q]) => Math.hypot(Math.max(0, Math.min(p[0], q[0]) - (r.x + r.w), r.x - Math.max(p[0], q[0])), Math.max(0, Math.min(p[1], q[1]) - (r.y + r.h), r.y - Math.max(p[1], q[1])));
    const own = new Set(segments.map(([p, q]) => `${p}|${q}`));
    const others = allSegments.filter(([p, q]) => !own.has(`${p}|${q}`));
    // Positive when another flow is nearer than the label's own, or a lane border touches the label or parts it from its flow.
    const ambiguity = r => {
      const [p, q] = segments.reduce((a, s) => gap(r, s) < gap(r, a) ? s : a), top = Math.min(p[1], q[1]), bottom = Math.max(p[1], q[1]);
      const [low, high] = r.y > bottom ? [bottom, r.y] : r.y + r.h < top ? [r.y + r.h, top] : [0, 0];
      return gap(r, [p, q]) - Math.min(Infinity, ...others.map(s => gap(r, s)))
        + (borders.some(y => (r.y < y + 3 && r.y + r.h > y - 3) || (y > low && y < high)) ? 1000 : 0);
    };
    let found, fallback;
    // The nearest clear distance wins anywhere along the flow; the longest segment's middle breaks ties.
    search: for (const distance of [10, 30, 50, 70, 90, 110]) for (const [a, b] of segments) {
      const horizontal = a[1] === b[1];
      const length = Math.abs(b[0] - a[0]) + Math.abs(b[1] - a[1]);
      const fractions = [0.5, 0.25, 0.75, ...Array.from({ length: Math.ceil(length / 20) }, (_, j) => (j * 20 + 10) / Math.max(1, length))];
      for (const t of fractions) for (const side of [-1, 1]) {
        if (found) break search;
        const cx = a[0] + (b[0] - a[0]) * t, cy = a[1] + (b[1] - a[1]) * t;
        const r = { x: cx - w / 2 + (horizontal ? 0 : side * (w / 2 + distance)), y: cy - h / 2 + (horizontal ? side * (h / 2 + distance) : 0), w, h };
        if (r.x < 90 || r.y < 45 || r.x + r.w > width + 30 || r.y + r.h > height + 35) continue;
        if (obstacles.some(o => overlap(r, o, 5)) || nameSlots.some(o => overlap(r, o)) || [...labels.values()].some(o => overlap(r, o, 5)) || allSegments.some(([p, q]) => intersects(p, q, r, 5)) || stubs.some(([p, q, owner]) => owner !== i && intersects(p, q, r, 15))) continue;
        { const score = ambiguity(r); if (score >= 0) { if (!fallback || score < fallback.score) fallback = { r, score }; continue; } }
        found = r; break search;
      }
    }
    if (!found) { ambiguous.push(i); found = fallback?.r; }
    // With no clear place at all, the label waits beside its flow for a layout with more room.
    if (!found) { unplaced.push(i); const [a, b] = segments[0]; found = { x: (a[0] + b[0]) / 2 - w / 2, y: (a[1] + b[1]) / 2 + 10, w, h }; }
    labels.set(i, found);
    for (let gx = Math.floor((found.x - 8) / STEP); gx <= Math.ceil((found.x + found.w + 8) / STEP); gx++) for (let gy = Math.floor((found.y - 8) / STEP); gy <= Math.ceil((found.y + found.h + 8) / STEP); gy++) {
      if (gx * STEP > found.x - 8 && gx * STEP < found.x + found.w + 8 && gy * STEP > found.y - 8 && gy * STEP < found.y + found.h + 8) blocked.add(gy * nx + gx);
    }
  };
  const routeOrder = flows.map((f, i) => i);
  if (spatialOrder) routeOrder.sort((a, b) => rank.get(flows[a].source) - rank.get(flows[b].source) || boxes.get(flows[a].source).y - boxes.get(flows[b].source).y || boxes.get(flows[a].target).y - boxes.get(flows[b].target).y || a - b);
  // A gateway end may move to a free vertex when that routes the flow more directly (a loop entering from above, say).
  const claimed = new Set([...vertex.entries()].map(([key, side]) => `${flows[+key.split(':')[0]][key.endsWith('out') ? 'source' : 'target']}:${side}`));
  const labelBelow = id => nodeLabels.has(id) && nodeLabels.get(id).y > boxes.get(id).y;
  const freeVertices = id => byId.get(id).type.endsWith('Gateway') ? ['top', 'bottom'].filter(side => !claimed.has(`${id}:${side}`) && !(side === 'bottom' && labelBelow(id))) : [];
  const moved = [];
  const stubCost = e => (Math.abs(e.from[0] - e.start[0]) + Math.abs(e.from[1] - e.start[1]) + Math.abs(e.to[0] - e.end[0]) + Math.abs(e.to[1] - e.end[1])) / STEP;
  for (const i of routeOrder) {
    const f = flows[i], original = { ...endpoints[i], exit: vertex.get(`${i}:out`), entry: vertex.get(`${i}:in`) };
    const options = [original,
      ...freeVertices(f.source).map(side => { const [from, start] = vertical(boxes.get(f.source), side); return { ...original, from, start, exit: side }; }),
      ...freeVertices(f.target).map(side => { const [to, end] = vertical(boxes.get(f.target), side); return { ...original, to, end, entry: side }; })];
    let best;
    for (const option of options) {
      const { from, start, end, to } = option, corner = [start[0], from[1]], bend = [end[0], to[1]];
      const found = search(start, end, i, heading(corner, start) === 4 ? heading(from, corner) : heading(corner, start), heading(end, bend) === 4 ? heading(bend, to) : heading(end, bend));
      if (found && (!best || found.cost + stubCost(option) < best.cost + stubCost(best.option))) best = { ...found, option };
    }
    if (!best) throw new Error(`No diagram route for ${graph.key} Flow_${i + 1}`);
    const { from, to, start, end, exit, entry } = best.option;
    for (const [id, old, now] of [[f.source, original.exit, exit], [f.target, original.entry, entry]]) if (old !== now) { if (old) claimed.delete(`${id}:${old}`); claimed.add(`${id}:${now}`); }
    if (exit !== original.exit) moved.push([`${i}:out`, exit]);
    if (entry !== original.entry) moved.push([`${i}:in`, entry]);
    endpoints[i] = { from, to, start, end };
    commit(best.path);
    routes[i] = simplify([from, [start[0], from[1]], start, ...best.path.slice(1, -1), end, [end[0], to[1]], to].filter((p, j, a) => !j || p[0] !== a[j - 1][0] || p[1] !== a[j - 1][1]));
  }
  stubs = endpoints.flatMap(({from, to, start, end}, owner) => [[from, [start[0], from[1]], owner], [[start[0], from[1]], start, owner], [end, [end[0], to[1]], owner], [[end[0], to[1]], to, owner]]);
  // An offset port followed by a horizontal run leaves a small step: slide the port along the outline to the run's line.
  const edgeX = (id, y, side) => {
    const b = boxes.get(id), n = byId.get(id), dy = Math.abs(y - (b.y + b.h / 2)), cx = b.x + b.w / 2;
    const half = n.type.endsWith('Gateway') ? (dy < 20 ? 20 - dy : null) : n.type.endsWith('Event') ? (dy < 20 ? Math.sqrt(400 - dy * dy) : null) : (dy < b.h / 2 ? b.w / 2 : null);
    return half === null ? null : Math.round(cx + (side === 'right' ? half : -half));
  };
  const ports = new Set(routes.flatMap((points, i) => [`${flows[i].source}:right:${points[0][1]}`, `${flows[i].target}:left:${points.at(-1)[1]}`]));
  routes.forEach((points, i) => {
    for (const [head, side, id] of [[true, 'right', flows[i].source], [false, 'left', flows[i].target]]) {
      const p = head ? points : [...points].reverse();
      if (p.length < 4 || p[0][1] !== p[1][1] || p[1][0] !== p[2][0] || p[2][1] !== p[3][1]) continue;
      const x = edgeX(id, p[2][1], side), key = `${id}:${side}:${p[2][1]}`;
      if (x === null || ports.has(key) || (side === 'right' ? x >= p[2][0] : x <= p[2][0])) continue;
      ports.delete(`${id}:${side}:${p[0][1]}`); ports.add(key);
      const fixed = [[x, p[2][1]], ...p.slice(3)];
      points = head ? fixed : fixed.reverse();
    }
    routes[i] = points;
  });
  // Labels go after every route, clear of all segments: a label never pushes a later flow into a detour.
  for (const i of routeOrder) if (flows[i].label) placeLabel(i, flows[i]);
  return { actors, boxes, laneBounds, nodeLabels, routes, labels, width, height, ambiguous, unplaced, rank, moved };
}

// Greedy routing order can trade one crossing for several later crossings. Compare complete plans.
function scoreLayout(layout) {
  const segments = layout.routes.map(points => points.slice(1).map((b, i) => [points[i], b]));
  let score = 0;
  for (const [i, first] of segments.entries()) for (const second of segments.slice(i + 1)) {
    let crossed = false;
    for (const [a, b] of first) for (const [c, d] of second) {
      const ah = a[1] === b[1], ch = c[1] === d[1];
      if (ah !== ch) {
        const [h1, h2, v1, v2] = ah ? [a, b, c, d] : [c, d, a, b];
        if (Math.min(h1[0], h2[0]) + 1 < v1[0] && v1[0] < Math.max(h1[0], h2[0]) - 1 && Math.min(v1[1], v2[1]) + 1 < h1[1] && h1[1] < Math.max(v1[1], v2[1]) - 1) crossed = true;
      } else if ((ah && a[1] === c[1]) || (!ah && a[0] === c[0])) {
        const axis = ah ? 0 : 1;
        const length = Math.min(Math.max(a[axis], b[axis]), Math.max(c[axis], d[axis])) - Math.max(Math.min(a[axis], b[axis]), Math.min(c[axis], d[axis]));
        if (length > 17) score += 1000 + length;
      }
    }
    if (crossed) score += 100;
  }
  // A label nearer another flow than its own misleads the reader like a crossing does.
  score += layout.ambiguous.length * 1000 + layout.unplaced.length * 100000;
  const conflicts = score;
  // A crossing is worth about 1000 px of detour or 20 bends: avoiding one must not send a flow around the diagram.
  for (const parts of segments) {
    score += Math.max(0, parts.length - 1) * 5;
    for (const [a, b] of parts) score += (Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1])) / 10;
  }
  return { score, conflicts };
}

export function layoutGraph(graph) {
  let best, bestScore = Infinity, failure;
  const plans = graph.flows.length < 6 ? [[14, true]] : [[14, true], [70, true], [14, false], [70, false]];
  for (const [penalty, spatial] of plans) {
    // A label without a clear place gets room: a wider gap after its flow's first column and a taller source lane.
    const room = { columns: new Set(), lanes: new Set(), vertices: new Map() };
    for (let attempt = 0; attempt < 6; attempt++) {
      let layout;
      try { layout = computeLayout(graph, penalty, spatial, room); } catch (error) { failure = error; break; }
      // Side ports were spread before some flows moved to a free vertex: spread them again without those flows.
      if (layout.moved.length) { for (const [key, side] of layout.moved) room.vertices.set(key, side); continue; }
      const { score, conflicts } = scoreLayout(layout);
      if (score < bestScore) { best = layout; bestScore = score; }
      if (!conflicts) return best;
      if (!layout.ambiguous.length) break;
      for (const i of layout.ambiguous) {
        const { source, target } = graph.flows[i];
        room.columns.add(Math.min(layout.rank.get(source), layout.rank.get(target)));
        room.lanes.add(graph.nodes.find(n => n.id === source).actor);
      }
    }
  }
  if (!best) throw failure;
  if (best.unplaced.length) throw new Error(`No clear label position for ${graph.key} Flow_${best.unplaced[0] + 1}: ${graph.flows[best.unplaced[0]].label}`);
  return best;
}
