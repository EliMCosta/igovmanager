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
  ];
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
  root.querySelector(".project-timeline-controls").prepend(menu);
  menu.addEventListener("keydown", event => { if (event.key === "Escape") { menu.open = false; summary.focus(); event.stopPropagation(); } });
  document.addEventListener("click", event => { if (!menu.contains(event.target)) menu.open = false; });

  function render(list, tasks) {
    if (!list) return;
    const byId = new Map(tasks.map(task => [task.id, task]));
    list.classList.add("gantt-columns-list");
    const columns = definitions.filter(([id]) => selected.has(id));
    const extra = columns.some(([id]) => id !== "progress");
    list.classList.toggle("gantt-columns-expanded", extra);
    list.style.setProperty("--gantt-columns-grid", `${extra ? "minmax(16rem, 1fr)" : "minmax(0, 1fr)"} ${columns.map(([, , width]) => width).join(" ")}`);
    list.style.setProperty("--gantt-columns-width", extra ? `calc(16rem + ${columns.map(([, , width]) => width).join(" + ")})` : "100%");
    const heading = list.querySelector(".project-gantt-list-heading");
    if (heading) {
      heading.replaceChildren(element("span", selected.has("assignee") ? gettext("Schedule item") : gettext("Schedule item / responsible")));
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
        meta = { copy, locate, description: copy.querySelector("small")?.cloneNode(true), type: task.structure_label || copy.querySelector(".project-structure-label")?.textContent || "" };
        metadata.set(row, meta);
      }
      row.querySelectorAll("[data-gantt-column-cell]").forEach(cell => cell.remove());
      const description = meta.copy.querySelector("small");
      if (description && meta.description) {
        if (!selected.has("type") && !selected.has("assignee")) description.replaceChildren(...[...meta.description.childNodes].map(child => child.cloneNode(true)));
        else description.textContent = [!selected.has("type") && meta.type, task.overdue && gettext("Late"), root.classList.contains("gantt-is-editing") && task.status_label, !selected.has("assignee") && task.assignee_name].filter(Boolean).join(" · ");
      }
      for (const [id] of columns) {
        const value = id === "start" || id === "end" ? (task[id] ? format.format(new Date(`${task[id]}T12:00:00`)) : "—") : id === "assignee" ? task.assignee_name : id === "status" ? task.status_label : id === "type" ? meta.type : `${task.progress}%`;
        const cell = element("span", value || "—", "gantt-column-cell"); cell.dataset.ganttColumnCell = id; cell.title = cell.textContent;
        row.append(cell);
      }
      meta.locate.textContent = "→";
    }
  }
  let currentTasks = JSON.parse(document.getElementById("project-gantt-data").textContent);
  root.ganttColumns = { render(list, tasks) { currentTasks = tasks; render(list, tasks); } };
  function update() {
    for (const [id, input] of inputs) input.checked = selected.has(id);
    try { localStorage.setItem(storageKey, JSON.stringify(definitions.filter(([id]) => selected.has(id)).map(([id]) => id))); } catch { /* Optional preference storage. */ }
    render(root.querySelector("[data-gantt-list]"), currentTasks);
  }
  render(root.querySelector("[data-gantt-list]"), currentTasks);
})();
