(() => {
  'use strict';
  const source = document.getElementById('ppm-gantt-data');
  if (!source) return;
  const rows = JSON.parse(source.textContent);
  const relations = JSON.parse(document.getElementById('ppm-relations-data').textContent);
  const byKey = new Map(rows.map(row => [row.key, row]));
  const tree = document.getElementById('ppm-tree');
  const host = document.getElementById('ppm-gantt');
  const scale = document.getElementById('ppm-scale');
  const stateKey = `ppm-gantt:${host.dataset.ppmState}`;
  let saved = {};
  try { saved = JSON.parse(sessionStorage.getItem(stateKey) || '{}') || {}; } catch { saved = {}; }
  const collapsed = new Set(Array.isArray(saved.collapsed) ? saved.collapsed.filter(key => typeof key === 'string') : []);
  const dated = rows.filter(row => row.start && row.end && !row.outside_period);
  const span = dated.length ? (Date.parse(dated.reduce((last,row) => row.end > last ? row.end : last, dated[0].end)) - Date.parse(dated.reduce((first,row) => row.start < first ? row.start : first, dated[0].start))) / 86400000 : 0;
  scale.value = ["Month","Quarter"].includes(saved.scale) ? saved.scale : span > 183 ? "Quarter" : "Month";
  function remember() {
    try { sessionStorage.setItem(stateKey, JSON.stringify({scale:scale.value, collapsed:[...collapsed]})); } catch { /* Preferences are optional when browser storage is unavailable. */ }
  }

  const escape = text => String(text).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const safeUrl = value => {
    if (typeof value !== 'string' || !value.trim()) return '#';
    const trimmed = value.trim();
    if (trimmed.startsWith('/') && !trimmed.startsWith('//')) return trimmed;
    try {
      if (typeof URL === 'function' && window.location?.origin) {
        const parsed = new URL(trimmed, window.location.origin);
        if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.origin === window.location.origin) return parsed.href;
      }
    } catch { /* Invalid URL */ }
    return '#';
  };
  let chartAbort = null;
  function createChart(target, taskList, options) {
    chartAbort?.abort();
    chartAbort = null;
    if (typeof AbortController !== 'function' || typeof document.addEventListener !== 'function') {
      return new Gantt(target, taskList, options);
    }
    chartAbort = new AbortController();
    const originalAdd = document.addEventListener;
    document.addEventListener = function (type, listener, opts) {
      const wrapped = typeof opts === 'boolean' ? { capture: opts, signal: chartAbort.signal } : { ...(opts || {}), signal: chartAbort.signal };
      return originalAdd.call(this, type, listener, wrapped);
    };
    try {
      return new Gantt(target, taskList, options);
    } finally {
      document.addEventListener = originalAdd;
    }
  }
  const visible = row => {let parent = row.parent; while (parent) {if (collapsed.has(parent)) return false; parent = byKey.get(parent)?.parent;} return true;};
  function render() {
    const focusedParent = document.activeElement?.closest?.('[data-ppm-parent]')?.dataset?.ppmParent || null;
    const shown = rows.filter(visible);
    chartAbort?.abort(); chartAbort = null;
    tree.replaceChildren(); host.replaceChildren();
    const scheduled = shown.filter(row => row.start && row.end && !row.outside_period);
    scheduled.forEach(row => {
      const element = document.createElement('div'); element.className = `ppm-tree-row ppm-${row.kind}`;
      let depth = 0, parent = row.parent;
      while (parent) {depth++; parent = byKey.get(parent)?.parent;}
      element.style.setProperty('--depth', depth);
      if (rows.some(child => child.parent === row.key)) {
        element.dataset.ppmParent = row.key;
        const toggle = document.createElement('button'); toggle.type = 'button';
        toggle.textContent = collapsed.has(row.key) ? '▸' : '▾';
        toggle.setAttribute('aria-label', interpolate(gettext("Expand or collapse %(value0)s"), {value0: row.name}, true));
        toggle.setAttribute('aria-expanded', String(!collapsed.has(row.key)));
        toggle.onclick = () => {collapsed.has(row.key) ? collapsed.delete(row.key) : collapsed.add(row.key); remember(); render();};
        element.append(toggle);
      }
      const link = document.createElement('a'); link.href = safeUrl(row.url); link.textContent = row.name; link.title = row.name + (row.original_start ? ' · ' + interpolate(gettext("%(start)s to %(end)s"), {start: row.original_start, end: row.original_end}, true) : ''); element.append(link);
      tree.append(element);
    });
    const unscheduled = document.getElementById('ppm-unscheduled');
    unscheduled.replaceChildren();
    shown.filter(row => !row.start || !row.end || row.outside_period).forEach(row => {
      const item = document.createElement('p');
      const link = document.createElement('a'); link.href = safeUrl(row.url); link.textContent = row.name; link.title = row.name + (row.original_start ? ' · ' + interpolate(gettext("%(start)s to %(end)s"), {start: row.original_start, end: row.original_end}, true) : '');
      item.append(link, document.createTextNode(row.outside_period ? gettext("· Outside the selected period") : gettext("· No dates"))); unscheduled.append(item);
    });
    const tasks = scheduled.map(row => ({id: row.key, name: escape((row.kind === 'milestone' ? '◆ ' : '') + row.name), start: row.start, end: row.end, progress: row.progress, custom_class: `ppm-${row.kind}`, dependencies: []}));
    const canonical = row => row.key.split('/').filter(part => part.startsWith('project:') || part.startsWith('program:')).at(-1);
    const edges = [];
    relations.filter(rel => rel.kind === 'DEPENDS' || rel.origin_code === 'OPERATIONAL').forEach(rel => {
      const matches = (row, side) => rel.origin_code === 'OPERATIONAL'
        ? row.task_id === rel[`${side}_task`]
        : canonical(row) === rel[side] && ['project','program'].includes(row.kind);
      const predecessors = scheduled.filter(row => matches(row, 'target'));
      const successors = scheduled.filter(row => matches(row, 'source'));
      for (const predecessor of predecessors) for (const successor of successors) {
        edges.push({id:rel.id, predecessor:predecessor.key, successor:successor.key, dependency_type:rel.kind === 'DEPENDS' ? 'FS' : rel.kind, lag:rel.lag || 0});
      }
    });
    if (tasks.length) {
      const firstDate = tasks.reduce((first, task) => task.start < first ? task.start : first, tasks[0].start);
      const lastDate = tasks.reduce((last, task) => task.end > last ? task.end : last, tasks[0].end);
      const quarter = {name:"Quarter", step:'3m', padding:[`${new Date(firstDate+'T12:00:00').getMonth()%3}m`, `${3-new Date(lastDate+'T12:00:00').getMonth()%3}m`], date_format:'YYYY-MM', column_width:180, lower_text: date => interpolate(gettext("Q%(value0)s"), {value0: Math.floor(date.getMonth()/3)+1}, true), upper_text: (date, previous) => !previous || date.getFullYear() !== previous.getFullYear() ? String(date.getFullYear()) : ''};
      const chart = createChart(host, tasks, {language:window.govticLocale.language.split('-')[0], readonly:true, popup:false, view_modes:document.getElementById('ppm-scale').value === "Quarter" ? [quarter, "Month"] : ["Month", quarter], infinite_padding:false, scroll_to:tasks.reduce((first, task) => task.start < first ? task.start : first, tasks[0].start), today_button:false, bar_height:24, padding:14, on_click: task => { const url = safeUrl(byKey.get(task.id)?.url); if (url && url !== '#') window.location.href = url; }});
      if (window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches) {
        host.querySelectorAll('animate').forEach(node => node.remove());
      }
      const scrollRegion = host.querySelector('.gantt-container');
      scrollRegion.tabIndex = 0;
      scrollRegion.setAttribute('role', 'region');
      scrollRegion.setAttribute('aria-label', gettext("Gantt"));
      window.GanttDependencies.render(chart, edges, key => byKey.get(key)?.name || key, false, { interactive: false });
      host.querySelectorAll('.gantt-dependency-target').forEach(target => target.remove());
    } else {
      (host.closest('.project-timeline') || host.parentElement || host)
        .querySelectorAll('[data-gantt-dependency-list="saved"]')
        .forEach(list => list.remove());
    }
    if (focusedParent) {
      const parentEl = [...tree.querySelectorAll('[data-ppm-parent]')].find(el => el.dataset.ppmParent === focusedParent);
      parentEl?.querySelector?.('button')?.focus?.({ preventScroll: true });
    }
    document.getElementById('ppm-gantt-status').textContent = interpolate(gettext("%(value0)s items with dates; %(value1)s without dates or out of period. Operational dependencies and visible relations are drawn in the schedule."), {value0: scheduled.length, value1: shown.length-scheduled.length}, true);
  }
  scale.onchange = () => {remember(); render();};
  document.getElementById('ppm-expand').onclick = () => {collapsed.clear(); remember(); render();};
  document.getElementById('ppm-collapse').onclick = () => {
    const parentKeys = new Set(rows.map(row => row.parent).filter(Boolean));
    rows.filter(row => row.start && row.end && !row.outside_period && parentKeys.has(row.key)).forEach(row => collapsed.add(row.key));
    remember();
    render();
  };
  render();
})();
