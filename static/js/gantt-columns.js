(() => {
  "use strict";
  const root = document.querySelector(".project-timeline[data-gantt-columns-user]");
  if (!root) return;
  const definitions = [
    ["start", gettext("Planned start date"), "9rem"],
    ["end", gettext("Planned end date"), "9rem"],
    ["assignee", gettext("Responsible person"), "12rem"],
    ["status", gettext("Status"), "9rem"],
    ["type", gettext("Type"), "10rem"],
    ["progress", gettext("Progress"), "5rem"],
    ["duration", gettext("Duration (working days)"), "7rem"],
    ["deadline", gettext("Deadline"), "9rem"],
    ["float", gettext("Total float (working days)"), "7rem"],
  ];
  const dateText = value => value ? format.format(new Date(`${value}T12:00:00`)) : "—";
  // Working days between planned start and end, on the project calendar (Python's WorkCalendar).
  const calendarSource = document.getElementById("project-calendar-data");
  const exceptions = new Map(calendarSource ? JSON.parse(calendarSource.textContent).map(day => [day.date, day.working]) : []);
  const workingDays = task => {
    if (!task.start || !task.end) return null;
    if (task.type === "MILESTONE") return 0;
    let count = 0;
    for (let day = new Date(`${task.start}T12:00:00`), end = new Date(`${task.end}T12:00:00`); day <= end; day.setDate(day.getDate() + 1)) {
      const key = `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(day.getDate()).padStart(2, "0")}`;
      if (exceptions.has(key) ? exceptions.get(key) : ![0, 6].includes(day.getDay())) count++;
    }
    return count;
  };
  const storageKey = `gantt-columns:v1:${root.dataset.ganttColumnsUser}:${root.dataset.ganttColumnsProject}`;
  let selected = new Set(["progress"]);
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    if (Array.isArray(saved) && saved.every(id => definitions.some(([key]) => key === id))) selected = new Set(saved);
  } catch { /* Display preferences remain usable without browser storage. */ }
  const metadata = new WeakMap();
  const format = new Intl.DateTimeFormat(window.govticLocale.language, { day: "2-digit", month: "short", year: "numeric" });
  const element = (tag, text, className) => {
    const result = document.createElement(tag);
    if (text != null) result.textContent = text;
    if (className) result.className = className;
    return result;
  };
  const menu = element("details", null, "gantt-columns-menu");
  const summary = element("summary", gettext("Columns"), "ui-button ui-button-small ui-button-secondary");
  const panel = element("div", null, "gantt-columns-options");
  menu.append(summary, panel);
  const inputs = new Map();
  for (const [id, label] of definitions) {
    const input = element("input"); input.type = "checkbox"; input.checked = selected.has(id); input.dataset.ganttColumn = id;
    const wrapper = element("label"); wrapper.append(input, document.createTextNode(label)); panel.append(wrapper); inputs.set(id, input);
    input.addEventListener("change", () => { input.checked ? selected.add(id) : selected.delete(id); update(); });
  }
  const reset = element("button", gettext("Reset columns"), "ui-button ui-button-small ui-button-secondary");
  reset.type = "button"; reset.addEventListener("click", () => { selected = new Set(["progress"]); update(); }); panel.append(reset);
  const headingControls = root.querySelector(".project-gantt-heading");
  if (headingControls) headingControls.append(menu);
  else root.querySelector(".project-timeline-controls").prepend(menu);
  const positionMenu = () => {
    if (!menu.open) return;
    const bounds = summary.getBoundingClientRect();
    panel.style.left = `${Math.max(8, Math.min(bounds.left, document.documentElement.getBoundingClientRect().width - panel.offsetWidth - 8))}px`;
    panel.style.top = `${Math.max(8, Math.min(bounds.bottom + 4, document.documentElement.clientHeight - panel.offsetHeight - 8))}px`;
  };
  menu.addEventListener("toggle", positionMenu);
  window.addEventListener("resize", positionMenu);
  document.addEventListener("scroll", positionMenu, { passive: true, capture: true });
  menu.addEventListener("keydown", event => { if (event.key === "Escape") { menu.open = false; summary.focus(); event.stopPropagation(); } });
  document.addEventListener("click", event => { if (!menu.contains(event.target)) menu.open = false; });

  function render(list, tasks) {
    if (!list) return;
    const byId = new Map(tasks.map(task => [task.id, task]));
    list.classList.add("gantt-columns-list");
    const columns = definitions.filter(([id]) => selected.has(id));
    const extra = columns.some(([id]) => id !== "progress");
    list.classList.toggle("gantt-columns-expanded", extra);
    list.style.setProperty("--gantt-columns-grid", `${extra ? "minmax(16rem, 1fr)" : "minmax(min-content, 1fr)"} ${columns.map(([, , width]) => width).join(" ")}`);
    list.style.setProperty("--gantt-columns-width", extra ? `calc(16rem + ${columns.map(([, , width]) => width).join(" + ")})` : "100%");
    const heading = list.querySelector(".project-gantt-list-heading");
    if (heading) {
      heading.replaceChildren(element("span", selected.has("assignee") ? gettext("Schedule item") : gettext("Schedule item / person responsible")));
      for (const [id, label] of columns) { const cell = element("span", label); cell.dataset.ganttColumnCell = id; heading.append(cell); }
    }
    for (const row of list.querySelectorAll("[data-gantt-row]")) {
      const task = byId.get(row.dataset.ganttRow);
      if (!task) continue;
      let meta = metadata.get(row);
      if (!meta) {
        const copy = row.querySelector(".project-gantt-row-copy");
        const locate = row.querySelector(".project-gantt-locate");
        if (!copy || !locate) continue;
        const name = element("div", null, "gantt-columns-name");
        const hierarchy = row.querySelectorAll(".project-hierarchy-toggle, .project-hierarchy-spacer");
        name.append(...hierarchy);
        name.append(copy, locate); row.prepend(name);
        const desc = copy.querySelector("small");
        const kindIcon = desc?.querySelector(".project-gantt-kind")?.cloneNode(true) || null;
        const critical = desc?.querySelector(".project-text-critical")?.cloneNode(true) || null;
        if (critical) critical.textContent = critical.textContent.replace(/\s*·\s*$/, "").trim();
        const warnings = desc ? [...desc.querySelectorAll(".project-text-overdue")].filter((node, idx) => !(task.overdue && idx === 0 && !node.title)).map(node => {
          const cloned = node.cloneNode(true);
          cloned.textContent = cloned.textContent.replace(/\s*·\s*$/, "").trim();
          return cloned;
        }) : [];
        meta = { copy, locate, description: desc?.cloneNode(true), kindIcon, critical, warnings, type: task.structure_label || copy.querySelector(".project-structure-label")?.textContent || "" };
        metadata.set(row, meta);
      }
      row.querySelectorAll("[data-gantt-column-cell]").forEach(cell => cell.remove());
      const description = meta.copy.querySelector("small");
      if (description && meta.description) {
        if (!selected.has("type") && !selected.has("assignee")) description.replaceChildren(...[...meta.description.childNodes].map(child => child.cloneNode(true)));
        else {
          const parts = [];
          if (!selected.has("type")) {
            const typeNodes = [];
            if (meta.kindIcon) typeNodes.push(meta.kindIcon.cloneNode(true));
            if (meta.type) typeNodes.push(element("span", meta.type, "project-structure-label"));
            if (typeNodes.length) parts.push(typeNodes);
          }
          if (task.overdue) parts.push([element("span", gettext("Late"), "project-text-overdue")]);
          if (meta.critical) parts.push([meta.critical.cloneNode(true)]);
          else if (task.critical) parts.push([element("span", gettext("Critical path"), "project-text-critical")]);
          if (root.classList.contains("gantt-is-editing") && task.status_label) parts.push([document.createTextNode(task.status_label)]);
          if (!selected.has("assignee") && task.assignee_name) parts.push([document.createTextNode(task.assignee_name)]);
          for (const warning of meta.warnings) parts.push([warning.cloneNode(true)]);
          description.replaceChildren();
          parts.forEach((nodes, index) => {
            if (index > 0) description.append(document.createTextNode(" · "));
            description.append(...nodes);
          });
        }
      }
      for (const [id] of columns) {
        const value = id === "start" || id === "end" ? dateText(task[id]) : id === "deadline" ? dateText(task.deadline) : id === "duration" ? workingDays(task) : id === "float" ? task.total_float : id === "assignee" ? task.assignee_name : id === "status" ? task.status_label : id === "type" ? meta.type : `${task.progress}%`;
        const cell = element("span", value == null || value === "" ? "—" : String(value), "gantt-column-cell"); cell.dataset.ganttColumnCell = id; cell.title = cell.textContent;
        row.append(cell);
      }
      meta.locate.textContent = "→";
    }
  }
  // The list/chart splitter lives in the layout, which the editor repopulates on every draw.
  const widthKey = `gantt-list-width:v1:${root.dataset.ganttColumnsUser}`;
  const layout = root.querySelector(".project-gantt-layout");
  const resizer = element("div", null, "gantt-list-resizer");
  Object.entries({ role: "separator", "aria-orientation": "vertical", tabindex: "0", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": "50", "aria-label": gettext("Resize schedule item list"), title: gettext("Drag to resize · double-click to reset") })
    .forEach(([key, value]) => resizer.setAttribute(key, value));
  // A focusable separator must expose its position (WCAG 4.1.2): the list's share of the layout.
  const updateValue = () => resizer.setAttribute("aria-valuenow", String(Math.round(100 * (root.querySelector("[data-gantt-list]")?.offsetWidth || 0) / (layout?.clientWidth || 1))));
  const setWidth = (width, save = false) => {
    if (width == null) layout.style.removeProperty("--gantt-list-width");
    else {
      width = Math.round(Math.max(160, Math.min(width, layout.clientWidth - 240)));
      layout.style.setProperty("--gantt-list-width", `${width}px`);
    }
    updateValue();
    if (save) try { width == null ? localStorage.removeItem(widthKey) : localStorage.setItem(widthKey, String(width)); } catch { /* Optional preference storage. */ }
  };
  resizer.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    event.preventDefault(); resizer.setPointerCapture(event.pointerId); root.classList.add("gantt-list-resizing");
    const left = layout.getBoundingClientRect().left;
    const move = moveEvent => setWidth(moveEvent.clientX - left);
    resizer.addEventListener("pointermove", move);
    resizer.addEventListener("lostpointercapture", () => {
      resizer.removeEventListener("pointermove", move); root.classList.remove("gantt-list-resizing");
      setWidth(root.querySelector("[data-gantt-list]").offsetWidth, true);
    }, { once: true });
  });
  resizer.addEventListener("keydown", event => {
    const step = { ArrowLeft: -16, ArrowRight: 16 }[event.key];
    if (!step) return;
    event.preventDefault(); setWidth(root.querySelector("[data-gantt-list]").offsetWidth + step * (event.shiftKey ? 4 : 1), true);
  });
  resizer.addEventListener("dblclick", () => setWidth(null, true));
  // Re-clamp when the layout narrows (window resize, leaving expanded mode) so the chart keeps its minimum width.
  if (layout) new ResizeObserver(() => { const width = parseFloat(layout.style.getPropertyValue("--gantt-list-width")); if (width && width > layout.clientWidth - 240) setWidth(width); }).observe(layout);
  const attachResizer = list => { if (layout && list && resizer.parentElement !== layout) layout.append(resizer); if (layout && list) updateValue(); };
  try { const saved = Number(localStorage.getItem(widthKey)); if (layout && saved) setWidth(saved); } catch { /* Optional preference storage. */ }
  let currentTasks = JSON.parse(document.getElementById("project-gantt-data").textContent);
  root.ganttColumns = { render(list, tasks) { currentTasks = tasks; render(list, tasks); attachResizer(list); } };
  function update() {
    for (const [id, input] of inputs) input.checked = selected.has(id);
    try { localStorage.setItem(storageKey, JSON.stringify(definitions.filter(([id]) => selected.has(id)).map(([id]) => id))); } catch { /* Optional preference storage. */ }
    const list = root.querySelector("[data-gantt-list]");
    render(list, currentTasks);
    window.GanttGroups?.syncRows(list, root.querySelector(".gantt-container"));
  }
  render(root.querySelector("[data-gantt-list]"), currentTasks);
  attachResizer(root.querySelector("[data-gantt-list]"));
})();
