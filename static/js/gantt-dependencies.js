(() => {
  "use strict";
  const svg = (tag, attrs) => {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    return element;
  };
  function endpoint(chart, id, port, wrappers = null) {
    const wrapper = wrappers
      ? wrappers.get(id)
      : [...chart.$svg.querySelectorAll(".bar-wrapper")].find(item => item.dataset.id === id);
    const bar = wrapper?.querySelector(".bar");
    if (!bar) return null;
    return { x: Number(bar.getAttribute("x")) + (port === "F" ? Number(bar.getAttribute("width")) : 0), y: Number(bar.getAttribute("y")) + Number(bar.getAttribute("height")) / 2 };
  }
  function roundedPath(points) {
    const route = points.filter(([x, y], index) => !index || x !== points[index - 1][0] || y !== points[index - 1][1]);
    let d = `M ${route[0][0]} ${route[0][1]}`;
    for (let index = 1; index < route.length - 1; index++) {
      const [x, y] = route[index], [beforeX, beforeY] = route[index - 1], [afterX, afterY] = route[index + 1];
      const incoming = Math.hypot(x - beforeX, y - beforeY), outgoing = Math.hypot(afterX - x, afterY - y);
      if ((x - beforeX) * (afterY - y) === (y - beforeY) * (afterX - x)) {
        d += ` L ${x} ${y}`;
        continue;
      }
      // Short segments share the available space between their two curves.
      const radius = Math.min(6, incoming / 2, outgoing / 2);
      d += ` L ${x - (x - beforeX) / incoming * radius} ${y - (y - beforeY) / incoming * radius}`;
      d += ` Q ${x} ${y} ${x + (afterX - x) / outgoing * radius} ${y + (afterY - y) / outgoing * radius}`;
    }
    const [x, y] = route[route.length - 1];
    return `${d} L ${x} ${y}`;
  }
  function dependencyLabel(dep, title) {
    const types = {
      FS: gettext("Finish to start"),
      SS: gettext("Start to start"),
      FF: gettext("Finish to finish"),
      SF: gettext("Start to finish"),
    };
    return interpolate(gettext("%(value0)s → %(value1)s · %(value2)s · %(value3)s"), {value0: title(dep.predecessor), value1: title(dep.successor), value2: types[dep.dependency_type || "FS"], value3: interpolate(ngettext("%(value0)s working day", "%(value0)s working days", Math.abs(dep.lag || 0)), {value0: dep.lag || 0}, true)}, true);
  }
  function textAlternative(chart, dependencies, title, provisional) {
    const root = chart.$svg.closest('.project-timeline') || chart.$svg.parentElement.parentElement;
    const kind = provisional ? 'preview' : 'saved';
    let details = root.querySelector(`[data-gantt-dependency-list="${kind}"]`);
    if (!details) {
      details = document.createElement('details');
      details.dataset.ganttDependencyList = kind;
      details.className = 'gantt-dependency-list';
      details.append(document.createElement('summary'), document.createElement('ul'));
      (root.querySelector(".project-gantt-legend-body") || root).append(details);
    }
    details.hidden = !dependencies.length;
    details.querySelector('summary').textContent = `${provisional ? gettext('Proposed dependencies') : gettext('Dependencies')} (${dependencies.length})`;
    const items = dependencies.map(dep => {
      const item = document.createElement('li');
      item.textContent = dependencyLabel(dep, title);
      return item;
    });
    details.querySelector('ul').replaceChildren(...items);
  }
  function render(chart, dependencies, title, provisional = false, options = {}) {
    if (!chart) return;
    const { interactive = true } = options || {};
    textAlternative(chart, dependencies, title, provisional);
    const className = provisional ? "gantt-provisional-links" : "gantt-typed-links";
    chart.$svg.querySelector(`.${className}`)?.remove();
    if (!provisional) chart.$svg.querySelectorAll(".arrow").forEach(item => { item.style.display = "none"; });
    const group = svg("g", { class: className });
    const wrappers = new Map([...chart.$svg.querySelectorAll(".bar-wrapper")].map(wrapper => [wrapper.dataset.id, wrapper]));
    if (!provisional) for (const wrapper of wrappers.values()) wrapper.style.removeProperty("--gantt-label-offset");
    const routes = [];
    const gaps = new Map();
    for (const dep of dependencies) {
      const type = dep.dependency_type || "FS";
      const from = endpoint(chart, dep.predecessor, type[0], wrappers), to = endpoint(chart, dep.successor, type[1], wrappers);
      if (!from || !to) continue;
      const halfRow = (chart.options.bar_height + chart.options.padding) / 2;
      const middle = from.y + (to.y >= from.y ? halfRow : -halfRow);
      const route = { dep, type, from, to, middle };
      routes.push(route);
      if (!gaps.has(middle)) gaps.set(middle, []);
      gaps.get(middle).push(route);
    }
    // Fan out horizontal runs within the space between rows.
    for (const siblings of gaps.values()) {
      const spacing = Math.min(4, Math.max(0, chart.options.padding - 6) / Math.max(1, siblings.length - 1));
      siblings.forEach((route, index) => { route.middle += (index - (siblings.length - 1) / 2) * spacing; });
    }
    const verticals = [];
    function verticalLane(x, start, end, direction) {
      const top = Math.min(start, end), bottom = Math.max(start, end);
      // Reuse a column only when its vertical runs do not overlap.
      while (verticals.some(lane => Math.abs(lane.x - x) < 5 && lane.top < bottom && lane.bottom > top)) x += direction * 5;
      verticals.push({ x, top, bottom });
      return x;
    }
    for (const { dep, type, from, to, middle } of routes) {
      const left = verticalLane(from.x + (type[0] === "F" ? 12 : -12), from.y, middle, type[0] === "F" ? 1 : -1);
      const right = verticalLane(to.x + (type[1] === "F" ? 12 : -12), middle, to.y, type[1] === "F" ? 1 : -1);
      if (!provisional) for (const [id, port, point, lane] of [[dep.predecessor, type[0], from, left], [dep.successor, type[1], to, right]]) {
        if (port !== "F") continue;
        const wrapper = wrappers.get(id);
        if (!wrapper) continue;
        const offset = Math.max(20, parseFloat(wrapper.style.getPropertyValue("--gantt-label-offset")) || 0, lane - point.x + 8);
        wrapper.style.setProperty("--gantt-label-offset", `${offset}px`);
      }
      const d = roundedPath([[from.x, from.y], [left, from.y], [left, middle], [right, middle], [right, to.y], [to.x, to.y]]);
      const label = dependencyLabel(dep, title);
      const link = svg("g", { class: "gantt-dependency-link" });
      link.append(svg("path", { d, class: "gantt-dependency-outline", fill: "none", "aria-hidden": "true" }));
      const line = svg("path", { d, class: "gantt-typed-line", fill: "none", "aria-hidden": "true" });
      const caption = svg("title", {}); caption.textContent = label; line.append(caption); link.append(line);
      const direction = type[1] === "F" ? 1 : -1;
      link.append(svg("path", { d: `M ${to.x + direction * 4} ${to.y - 3} L ${to.x} ${to.y} L ${to.x + direction * 4} ${to.y + 3}`, class: "gantt-typed-line", fill: "none", "aria-hidden": "true" }));
      if (!provisional && interactive) link.append(svg("path", { d, class: "gantt-dependency-target", fill: "none", "data-dependency": dep.id, tabindex: 0, role: "button", "aria-label": label }));
      group.append(link);
    }
    // Put hit paths below bars so nodes, resizing and labels retain their own hit regions.
    const bars = chart.$svg.querySelector(".bar-wrapper .bar");
    const layer = bars?.closest(".bar-wrapper")?.parentElement;
    if (layer?.parentElement === chart.$svg) chart.$svg.insertBefore(group, layer);
    else chart.$svg.append(group);
  }
  window.GanttDependencies = { render, endpoint };
})();
