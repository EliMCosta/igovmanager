(() => {
  "use strict";
  const svg = (tag, attrs) => {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    return element;
  };
  function endpoint(chart, id, port) {
    const wrapper = [...chart.$svg.querySelectorAll(".bar-wrapper")].find(item => item.dataset.id === id);
    const bar = wrapper?.querySelector(".bar");
    if (!bar) return null;
    return { x: Number(bar.getAttribute("x")) + (port === "F" ? Number(bar.getAttribute("width")) : 0), y: Number(bar.getAttribute("y")) + Number(bar.getAttribute("height")) / 2 };
  }
  function render(chart, dependencies, title, provisional = false) {
    if (!chart) return;
    const className = provisional ? "gantt-provisional-links" : "gantt-typed-links";
    chart.$svg.querySelector(`.${className}`)?.remove();
    if (!provisional) chart.$svg.querySelectorAll(".arrow").forEach(item => { item.style.display = "none"; });
    const group = svg("g", { class: className });
    for (const dep of dependencies) {
      const type = dep.dependency_type || "FS";
      const from = endpoint(chart, dep.predecessor, type[0]), to = endpoint(chart, dep.successor, type[1]);
      if (!from || !to) continue;
      const left = from.x + (type[0] === "F" ? 12 : -12), right = to.x + (type[1] === "F" ? 12 : -12);
      const halfRow = (chart.options.bar_height + chart.options.padding) / 2;
      const middle = from.y + (to.y >= from.y ? halfRow : -halfRow);
      const d = `M ${from.x} ${from.y} H ${left} V ${middle} H ${right} V ${to.y} H ${to.x}`;
      const label = `${title(dep.predecessor)} → ${title(dep.successor)} · ${type} · ${dep.lag || 0} dias úteis`;
      const line = svg("path", { d, class: "gantt-typed-line", fill: "none", "aria-label": label });
      const caption = svg("title", {}); caption.textContent = label; line.append(caption); group.append(line);
      const direction = type[1] === "F" ? 1 : -1;
      group.append(svg("path", { d: `M ${to.x + direction * 4} ${to.y - 3} L ${to.x} ${to.y} L ${to.x + direction * 4} ${to.y + 3}`, class: "gantt-typed-line", fill: "none" }));
      if (!provisional) group.append(svg("path", { d, class: "gantt-dependency-target", fill: "none", "data-dependency": dep.id, tabindex: 0, role: "button", "aria-label": label }));
    }
    // Put hit paths below bars so nodes, resizing and labels retain their own hit regions.
    const bars = chart.$svg.querySelector(".bar-wrapper .bar");
    const layer = bars?.closest(".bar-wrapper")?.parentElement;
    if (layer?.parentElement === chart.$svg) chart.$svg.insertBefore(group, layer);
    else chart.$svg.append(group);
  }
  window.GanttDependencies = { render, endpoint };
})();
