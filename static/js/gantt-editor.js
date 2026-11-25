(() => {
  "use strict";
  const source = document.getElementById("project-gantt-editor-data");
  if (!source) return;
  const base = JSON.parse(source.textContent);
  const detailURLs = new Map(JSON.parse(document.getElementById("project-gantt-data").textContent).map(task => [task.id, task.url]));
  const root = document.querySelector(".project-timeline");
  const toolbar = root.querySelector("[data-gantt-editor-toolbar]");
  const lagText = lag => interpolate(ngettext("%(value0)s working day", "%(value0)s working days", Math.abs(Number(lag) || 0)), {value0: lag || 0}, true);
  const dayText = value => value ? window.govticLocale.date(new Date(`${value}T00:00:00Z`), {timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit"}) : value;
  const message = root.querySelector("[data-gantt-editor-message]");
  const exceptions = JSON.parse(document.getElementById("project-calendar-data").textContent);
  const calendar = new Map(exceptions.map(day => [day.date, day.working]));
  const $ = selector => root.querySelector(selector);
  const clone = value => structuredClone(value);
  const date = value => new Date(`${value}T12:00:00`);
  const key = day => `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(day.getDate()).padStart(2, "0")}`;
  const add = (value, count) => { const day = date(value); day.setDate(day.getDate() + count); return key(day); };
  const working = value => calendar.has(value) ? calendar.get(value) : ![0, 6].includes(date(value).getDay());
  const snap = (value, direction = 1) => { while (!working(value)) value = add(value, direction); return value; };
  const workAdd = (value, count) => { const direction = Math.sign(count); while (count) { value = add(value, direction); if (working(value)) count -= direction; } return value; };
  const duration = task => { let count = 0; for (let day = task.start; day <= task.end; day = add(day, 1)) if (working(day)) count++; return Math.max(1, count); };
  const escape = value => { const span = document.createElement("span"); span.textContent = value; return span.innerHTML; };
  const labels = { TODO: gettext("To do"), IN_PROGRESS: gettext("In progress"), WAITING: gettext("Waiting"), BLOCKED: gettext("Blocked"), DONE: gettext("Completed"), CANCELLED: gettext("Cancelled") };
  const targets = { start: "IN_PROGRESS", wait: "WAITING", block: "BLOCKED", done: "DONE", cancel: "CANCELLED", reopen: "TODO" };
  const storageKey = `gantt-view:${base.project}`;
  let active = false, busy = false, selected = null, selectedLink = null, linking = null, pointer = null;
  let selectedIds = new Set(), connection = null;
  let history = [], future = [], tasks = [], dependencies = [], chart = null, chartAbort = null, reviewToken = null;
  let host, list, scale, startButton, todayButton, dialog, panelOrigin = null;
  const csrfToken = () => {
    const input = toolbar.querySelector('[name="csrfmiddlewaretoken"]');
    if (input?.value) return input.value;
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  };
  function createChart(target, data, options) {
    chartAbort?.abort();
    chartAbort = new AbortController();
    const originalAdd = document.addEventListener;
    document.addEventListener = function (type, listener, opts) {
      const wrapped = typeof opts === "boolean" ? { capture: opts, signal: chartAbort.signal } : { ...(opts || {}), signal: chartAbort.signal };
      return originalAdd.call(this, type, listener, wrapped);
    };
    try {
      return new window.Gantt(target, data, options);
    } finally {
      document.addEventListener = originalAdd;
    }
  }
  let visibleIds = new Set(JSON.parse(document.getElementById("project-gantt-data").textContent).map(row => row.id));
  const initialVisibleIds = new Set(visibleIds);
  let collapsed = new Set();
  let previewChanges = [], previewTransitions = {}, nextRef = 0;
  const draftLink = ref => String(ref).startsWith("link:");
  // Links created and removed in the same draft cancel out, so they never reach the server.
  const operations = () => {
    const ops = history.flat(), dropped = new Set(ops.filter(op => op.type === "remove_dependency" && draftLink(op.ref)).map(op => op.ref));
    return ops.filter(op => !dropped.has(op.ref));
  };
  const defaultDay = () => {
    const today = base.today || key(new Date()), day = today < base.start ? base.start : today > base.end ? base.end : today;
    const next = snap(day); return next <= base.end ? next : snap(day, -1);
  };
  const say = text => { message.textContent = text; };
  const node = (tag, text, attrs = {}) => { const element = document.createElement(tag); if (text !== null) element.textContent = text; for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value); return element; };
  const button = (text, callback, icon) => {
    const element = node("button", text, { type: "button", class: "ui-button ui-button-small ui-button-secondary" });
    if (icon) window.GovActionUI.setIcon(element, icon, text);
    element.addEventListener("click", callback);
    return element;
  };
  const svg = (tag, attrs) => { const element = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value); return element; };
  let taskIndex = new Map(), childrenIndex = new Map();
  const indexTasks = () => {
    taskIndex = new Map(tasks.map(task => [task.id, task]));
    childrenIndex = new Map();
    for (const task of tasks) {
      if (!childrenIndex.has(task.parent)) childrenIndex.set(task.parent, []);
      childrenIndex.get(task.parent).push(task);
    }
  };
  const current = id => taskIndex.get(id);
  const isGroup = task => task.type === "PACKAGE" || childrenIndex.has(task.id);
  // A source task (a process step) is rescheduled only when the server says its dates are the project's.
  const canDates = task => !isGroup(task) && task.status === "TODO" && (task.source_managed ? task.capabilities.dates : task.capabilities.manage);
  const canEdit = task => !task.source_managed && !["DONE", "CANCELLED"].includes(task.status) && task.capabilities.manage;
  const visibleTasks = () => tasks.filter(task => {
    if (!visibleIds.has(task.id) || !task.start || !task.end) return false;
    let parent = current(task.parent);
    while (parent) { if (collapsed.has(parent.id)) return false; parent = current(parent.parent); }
    return true;
  });

  const assignmentUsers = task => base.assignment_groups?.[task?.assignment_group]
    ?? base.users_by_unit?.[task?.unit] ?? base.users;

  function derive() {
    tasks = clone(base.tasks);
    indexTasks();
    dependencies = clone(base.dependencies);
    visibleIds = new Set(initialVisibleIds);
    for (const op of operations()) {
      let task = current(op.ref);
      if (op.type === "create") {
        task = { id: op.ref, title: op.title, start: op.start, end: op.end, type: op.structure_type,
          parent: op.parent || null, status: "TODO", assignee: op.assignee, progress: 0, priority: "NORMAL",
          capabilities: clone(base.new_task_capabilities), required_role: op.required_role, required_capability: op.required_capability,
          scheduling_mode: op.scheduling_mode || base.default_scheduling_mode || "AUTO", working_duration:op.working_duration ?? null, earliest_start:op.earliest_start || null, deadline:op.deadline || null,
          acceptance_criteria: op.acceptance_criteria || "", custom_values: clone(op.custom_values || {}), template: op.template || null, source_managed: false };
        tasks.push(task); taskIndex.set(task.id, task); visibleIds.add(task.id);
      } else if (op.type === "update") {
        if (!task) throw new Error(gettext("A task in your draft no longer exists in the project. Discard or undo the conflicting change."));
        task.title = op.title;
        if (op.custom_values) task.custom_values = clone(op.custom_values);
      } else if (op.type === "scheduling") {
        if (!task) throw new Error(gettext("A task in your draft no longer exists in the project. Discard or undo the conflicting change."));
        const { type, ref, ...fields } = op;
        Object.assign(task, fields);
      } else if (op.type === "dates") {
        if (!task) throw new Error(gettext("A task in your draft no longer exists in the project. Discard or undo the conflicting change."));
        task.start = op.start; task.end = op.end; visibleIds.add(task.id);
      } else if (op.type === "assign") {
        if (!task) throw new Error(gettext("A task in your draft no longer exists in the project. Discard or undo the conflicting change."));
        task.assignee = op.assignee; if (op.assignee === null) task.status = "TODO";
      } else if (op.type === "transition") {
        if (!task) throw new Error(gettext("A task in your draft no longer exists in the project. Discard or undo the conflicting change."));
        task.status = op.target_status || targets[op.action];
      } else if (op.type === "dependency") {
        dependencies = dependencies.filter(dep => dep.id !== op.ref);
        dependencies.push({ id: op.ref, predecessor: op.predecessor, successor: op.successor, lag: op.lag, dependency_type: op.dependency_type || base.dependencies.find(dep => dep.id === op.ref)?.dependency_type || "FS" });
      } else if (op.type === "remove_dependency") dependencies = dependencies.filter(dep => dep.id !== op.ref);
    }
    for (const task of tasks) if (previewTransitions[task.id]) task.capabilities.transitions = previewTransitions[task.id];
    for (const change of previewChanges) if (change.kind === "task" && current(change.id)) Object.assign(current(change.id), change.after);
    indexTasks();
    // Mirrors project_queries._rollup_rows and models.leaf_done_share so edit mode shows the server's progress.
    const totals = ["leaf_total", "leaf_done", "leaf_estimated", "leaf_hours", "leaf_done_estimated", "leaf_done_hours"];
    const doneShare = task => {
      if (!task.leaf_estimated || !task.leaf_hours) return task.leaf_done;
      const average = task.leaf_hours / task.leaf_estimated;
      const doneWeight = task.leaf_done_hours + (task.leaf_done - task.leaf_done_estimated) * average;
      return task.leaf_total * doneWeight / (task.leaf_hours + (task.leaf_total - task.leaf_estimated) * average);
    };
    const roll = task => {
      const children = childrenIndex.get(task.id) || [];
      for (const child of children) roll(child);
      if (!children.length && task.type !== "PACKAGE") {
        // models.completion: done is whole, other statuses count their reported percent (to do is 0).
        const leaf = task.type === "ACTIVITY" && task.status !== "CANCELLED" ? 1 : 0;
        const done = leaf * (task.status === "DONE" ? 1 : task.status === "TODO" ? 0 : Math.min(task.percent_complete || 0, 99) / 100);
        const hours = leaf && task.estimated_hours ? Number(task.estimated_hours) : 0, estimated = hours ? 1 : 0;
        Object.assign(task, { leaf_total: leaf, leaf_done: done, leaf_estimated: estimated, leaf_hours: hours, leaf_done_estimated: estimated * done, leaf_done_hours: hours * done });
        return;
      }
      const live = children.filter(child => child.status !== "CANCELLED");
      for (const name of totals) task[name] = live.reduce((total, child) => total + child[name], 0);
      task.start = live.map(child => child.start).filter(Boolean).sort()[0] || null;
      task.end = live.map(child => child.end).filter(Boolean).sort().at(-1) || null;
      // A childless package keeps a terminal status, as on the server.
      if (!children.length && ["DONE", "CANCELLED"].includes(task.status)) return;
      task.status = children.length && !live.length ? "CANCELLED" : live.length && live.every(child => child.status === "DONE") ? "DONE" : live.some(child => child.status !== "TODO") ? "IN_PROGRESS" : "TODO";
    };
    tasks.filter(task => !current(task.parent)).forEach(roll);
    for (const task of tasks) {
      const owner = assignmentUsers(task).find(user => String(user.id) === String(task.assignee));
      if (owner) task.assignee_name = owner.label;
      else if (!task.assignee) task.assignee_name = task.required_role || task.required_capability ? gettext("Task pool") : gettext("Unassigned");
      task.status_label = labels[task.status];
      task.structure_role = task.structure_role || (task.type === "PACKAGE" ? (task.parent ? "WORK_PACKAGE" : "DELIVERY") : task.type === "MILESTONE" ? "MILESTONE" : current(task.parent)?.type === "ACTIVITY" ? "SUBTASK" : "TASK");
      task.structure_label = { DELIVERY: gettext("Delivery / phase"), WORK_PACKAGE: gettext("Work package"), TASK: gettext("Task"), SUBTASK: gettext("Subtask"), MILESTONE: gettext("Milestone") }[task.structure_role];
      task.progress = task.leaf_total ? Math.round(doneShare(task) * 100 / task.leaf_total) : task.status === "DONE" ? 100 : 0;
    }
    const ordered = [];
    const visit = task => { ordered.push(task); (childrenIndex.get(task.id) || []).forEach(visit); };
    tasks.filter(task => !current(task.parent)).forEach(visit);
    tasks = ordered;
    if (selected && !current(selected)) { selected = null; $("[data-gantt-selection]").replaceChildren(node("span", gettext("Select a task to edit."))); }
    if (selectedLink && !dependencies.some(dep => dep.id === selectedLink)) selectedLink = null;
  }

  function controls() {
    root.dataset.ganttPending = String(history.length > 0);
    $("[data-gantt-undo]").disabled = busy || !history.length;
    $("[data-gantt-redo]").disabled = busy || !future.length;
    $("[data-gantt-review]").disabled = busy || !history.length;
    $("[data-gantt-new]").disabled = busy || !base.can_create;
    $("[data-gantt-discard]").disabled = busy;
    const recalculate = $("[data-gantt-recalculate]");
    if (recalculate) recalculate.disabled = busy;
    $("[data-gantt-discard]").textContent = history.length ? gettext("Discard and exit") : gettext("Exit editing");
    root.setAttribute("aria-busy", String(busy));
  }

  function draftMessage() {
    const draft = operations(), count = draft.filter(op => op.type !== "recalculate").length;
    if (draft.length && !count) return gettext("Schedule recalculation pending review.");
    return interpolate(ngettext("%(value0)s pending change.", "%(value0)s pending changes.", count), {value0: count}, true);
  }

  function push(batch) {
    if (busy || !batch.length) return;
    if (operations().length + batch.length > 200) { say(gettext("The draft has reached the limit of changes. Apply or undo changes before continuing.")); return; }
    history.push(batch); future = []; reviewToken = null; previewChanges = []; previewTransitions = {};
    derive(); draw(); controls(); say(draftMessage());
    return true;
  }

  function choose(id, focus = false, toggle = false, preserve = false) {
    if (toggle) { if (selectedIds.has(id)) selectedIds.delete(id); else selectedIds.add(id); }
    else if (!preserve) selectedIds = new Set(id ? [id] : []);
    selected = selectedIds.has(id) ? id : [...selectedIds].at(-1) || null; selectedLink = null;
    id = selected;
    if (id && rowWindow.select(visibleTasks(), id)) {
      draw();
      if (focus) {
        const bar = [...host.querySelectorAll(".bar-wrapper")].find(element => element.dataset.id === id);
        (bar || host)?.focus({ preventScroll: true });
      }
      return;
    }
    for (const element of root.querySelectorAll("[data-gantt-row], .bar-wrapper")) {
      const elementId = element.dataset.ganttRow || element.dataset.id;
      const match = selectedIds.has(elementId);
      element.classList.toggle("is-active", elementId === selected);
      element.classList.toggle("is-selected", match);
      if (element.classList.contains("bar-wrapper")) element.setAttribute("aria-pressed", String(match));
    }
    const task = current(id);
    if (task) {
      const selection = $("[data-gantt-selection]");
      selection.replaceChildren(node("span", interpolate(gettext("%(value0)s selected · Ctrl + click to select"), {value0: selectedIds.size}, true)), node("strong", task.title), node("span", `${task.structure_label ? `${task.structure_label} · ` : ""}${task.status_label} · ${task.assignee_name} · ${task.start || gettext("No start date")} → ${task.end || gettext("No end date")}`),
        button(gettext("Edit task"), () => taskPanel(id), "edit"), button(gettext("Dependencies"), () => dependencyPanel(id), "link"));
      if (detailURLs.get(id)) selection.append(node("a", gettext("View details"), { href: detailURLs.get(id) }));
      if (!canDates(task)) selection.append(node("span", isGroup(task) ? gettext("Dates calculated by the children.") : task.capabilities.reason || gettext("This task does not allow rescheduling.")));
    }
    if (!task) $("[data-gantt-selection]").replaceChildren(node("span", gettext("0 selected · Ctrl + click to select")));
    if (focus) host.focus({ preventScroll: true });
  }

  let rowWindow;

  function draw() {
    const activeEl = document.activeElement;
    let focusTarget = null;
    if (activeEl && root.contains(activeEl)) {
      if (activeEl.closest(".bar-wrapper")) focusTarget = { kind: "bar", id: activeEl.closest(".bar-wrapper").dataset.id };
      else if (activeEl.closest("[data-dependency]")) focusTarget = { kind: "dep", id: activeEl.closest("[data-dependency]").dataset.dependency };
      else if (activeEl.classList.contains("project-hierarchy-toggle") && activeEl.closest("[data-gantt-row]")) focusTarget = { kind: "toggle", id: activeEl.closest("[data-gantt-row]").dataset.ganttRow };
      else if (activeEl.classList.contains("project-gantt-locate") && activeEl.closest("[data-gantt-row]")) focusTarget = { kind: "locate", id: activeEl.closest("[data-gantt-row]").dataset.ganttRow };
      else if (activeEl === host) focusTarget = { kind: "host" };
      else if (activeEl === list) focusTarget = { kind: "list" };
    }
    const restoreFocus = () => {
      if (!focusTarget) return;
      let target = null;
      if (focusTarget.kind === "bar") target = [...host.querySelectorAll(".bar-wrapper")].find(item => item.dataset.id === focusTarget.id);
      else if (focusTarget.kind === "dep") target = [...host.querySelectorAll("[data-dependency]")].find(item => item.dataset.dependency === focusTarget.id);
      else if (focusTarget.kind === "toggle") target = [...list.querySelectorAll("[data-gantt-row]")].find(item => item.dataset.ganttRow === focusTarget.id)?.querySelector(".project-hierarchy-toggle");
      else if (focusTarget.kind === "locate") target = [...list.querySelectorAll("[data-gantt-row]")].find(item => item.dataset.ganttRow === focusTarget.id)?.querySelector(".project-gantt-locate");
      else if (focusTarget.kind === "list") target = list;
      (target || host)?.focus({ preventScroll: true });
    };
    const previous = chart && !rowWindow.changed ? { left: chart.$container.scrollLeft, top: chart.$container.scrollTop } : null;
    rowWindow.changed = false;
    const allRows = visibleTasks();
    const rows = rowWindow.slice(allRows);
    const shownIds = new Set(allRows.map(task => task.id));
    selectedIds = new Set([...selectedIds].filter(id => shownIds.has(id)));
    if (selected && !shownIds.has(selected)) {
      selected = [...selectedIds].at(-1) || null;
      if (!selected) $("[data-gantt-selection]").replaceChildren(node("span", gettext("0 selected · Ctrl + click to select")));
    }
    const hierarchyControls = $("[data-hierarchy-controls]");
    if (hierarchyControls) hierarchyControls.hidden = !tasks.some(isGroup);
    const heading = node("div", null, { class: "project-gantt-list-heading" });
    heading.append(node("span", gettext("Schedule item / person responsible")), node("span", gettext("Progress")));
    list.replaceChildren(heading);
    for (const task of rows) {
      const row = node("div", null, { class: `project-gantt-row project-status-${task.status.toLowerCase()}${isGroup(task) ? " is-group" : ""}`, "data-gantt-row": task.id, "data-structure-role": task.structure_role });
      let depth = 0, parent = current(task.parent);
      while (parent) { depth++; parent = current(parent.parent); }
      row.style.setProperty("--task-depth", depth);
      if (isGroup(task)) {
        const toggle = button(collapsed.has(task.id) ? "+" : "−", () => { if (collapsed.has(task.id)) collapsed.delete(task.id); else collapsed.add(task.id); draw(); });
        toggle.className = "project-hierarchy-toggle";
        toggle.setAttribute("aria-label", interpolate(collapsed.has(task.id) ? gettext("Expand %(value0)s") : gettext("Collapse %(value0)s"), {value0: task.title}, true));
        toggle.setAttribute("aria-expanded", String(!collapsed.has(task.id)));
        row.append(toggle);
      } else row.append(node("span", "", { class: "project-hierarchy-spacer" }));
      const copy = node("span", null, { class: "project-gantt-row-copy" });
      const title = node("span", null, { class: "project-gantt-row-title" });
      title.append(node("span", "", { class: "project-status-dot", role: "img", "aria-label": task.status_label }));
      title.append(node("span", `${task.type === "MILESTONE" ? "◆ " : ""}${task.process_step ? `⚙ ${gettext("Process step")} · ` : ""}${task.title}`, { class: "gantt-editor-title", title: task.title }));
      const description = node("small");
      if (["DELIVERY", "WORK_PACKAGE"].includes(task.structure_role)) description.append(node("span", "", {
        class: `project-gantt-kind project-gantt-kind-${task.structure_role.toLowerCase()}`, "aria-hidden": "true", title: task.structure_label,
      }));
      description.append([task.structure_label, task.status_label, task.assignee_name || (task.required_role || task.required_capability ? gettext("Task pool") : gettext("Unassigned"))].filter(Boolean).join(" · "));
      copy.append(title, description);
      const locate = button(`${task.progress}% →`, () => { choose(task.id, true); chart?.set_scroll_position(task.start); });
      locate.className = "project-gantt-locate"; locate.setAttribute("aria-label", interpolate(gettext("Locate %(value0)s"), { value0: task.title }, true));
      row.append(copy, locate);
      row.addEventListener("click", event => { if (!event.target.closest("button")) choose(task.id, false, event.ctrlKey || event.metaKey); });
      row.addEventListener("dblclick", event => { if (!event.ctrlKey && !event.metaKey && !connection) taskPanel(task.id); });
      list.append(row);
    }
    root.ganttColumns?.render(list, rows);
    chartAbort?.abort(); chartAbort = null;
    host.replaceChildren(); chart = null;
    if (!rows.length) {
      host.append(node("p", gettext("No item programmed in this selection. Use New task or select an item without programming."), { class: "p-3" }));
      list.style.height = "120px"; list.style.paddingBottom = "";
      if (selected) choose(selected, false, false, true);
      restoreFocus();
      return;
    }
    const shown = new Set(rows.map(task => task.id));
    const predecessors = new Map();
    for (const dep of dependencies) {
      if (!shown.has(dep.predecessor) || !shown.has(dep.successor)) continue;
      if (!predecessors.has(dep.successor)) predecessors.set(dep.successor, []);
      predecessors.get(dep.successor).push(dep.predecessor);
    }
    const geometry = window.GanttGroups.dimensions(root);
    chart = createChart(host, rows.map(task => ({
      id: task.id, name: escape(`${task.process_step ? `⚙ ${gettext("Process step")} · ` : ""}${task.title}`), start: task.start, end: task.end, progress: task.progress,
      dependencies: predecessors.get(task.id) || [],
      custom_class: `project-status-${task.status.toLowerCase()}`,
    })), {
      view_mode: scale.value, language: window.govticLocale.language.split('-')[0], readonly: true, ...geometry.options,
      container_height: Math.min(480, geometry.headerHeight + rows.length * geometry.rowHeight + 18),
      infinite_padding: false, scroll_to: rows.map(task => task.start).sort()[0], auto_move_label: false,
      move_dependencies: false, snap_at: "1d", popup: false, today_button: false,
      is_weekend: day => !working(key(day)), holidays: { "var(--gantt-weekend-color)": "weekend", "var(--gov-danger-soft)": exceptions.filter(day => !day.working).map(day => ({ date: day.date, name: day.label || gettext("Calendar exception") })) },
    });
    root.ganttZoom?.apply(chart);
    for (const wrapper of host.querySelectorAll(".bar-wrapper")) {
      const task = current(wrapper.dataset.id), bar = wrapper.querySelector(".bar");
      wrapper.setAttribute("role", "button"); wrapper.setAttribute("tabindex", "0");
      wrapper.setAttribute("aria-label", interpolate(gettext("%(value0)s, %(value1)s, %(value2)s, %(value3)s% completed, %(value4)s to %(value5)s. Enter to edit."), {value0: task.title, value1: task.structure_label, value2: task.status_label, value3: task.progress, value4: task.start, value5: task.end}, true));
      const x = Number(bar.getAttribute("x")), y = Number(bar.getAttribute("y")), width = Number(bar.getAttribute("width"));
      const height = Number(bar.getAttribute("height"));
      if (task.type === "MILESTONE") {
        bar.setAttribute("width", "14"); bar.setAttribute("height", "14");
        bar.setAttribute("y", y + (height - 14) / 2);
        bar.setAttribute("transform", `rotate(45 ${x + 7} ${y + height / 2})`);
        wrapper.querySelector(".bar-progress").style.display = "none";
        const label = wrapper.querySelector(".bar-label"); label.classList.add("big"); label.setAttribute("x", x + 36);
      }
      if (canDates(task)) {
        wrapper.classList.add("gantt-editable");
        wrapper.append(svg("rect", { x: x - 1, y: y - 1.5, width: Math.max(14, task.type === "MILESTONE" ? 14 : width) + 2, height: height + 3, fill: "transparent", "data-gesture": "move", class: "gantt-move-target" }));
        if (task.type !== "MILESTONE") for (const [side, at] of [["left", x], ["right", x + width]]) {
          wrapper.append(svg("rect", { x: at - 4, y: y - 1.5, width: 8, height: height + 3, rx: 2, "data-gesture": side, class: "gantt-resize-target" }));
        }
      }
      const barLabel = wrapper.querySelector(".bar-label.big");
      if (barLabel && task.type !== "MILESTONE") barLabel.setAttribute("x", Math.max(Number(barLabel.getAttribute("x")), x + width + 22));
      if (!isGroup(task)) for (const port of ["S", "F"]) wrapper.append(svg("circle", {
        cx: port === "S" ? x - 11 : x + (task.type === "MILESTONE" ? 14 : width) + 11,
        cy: y + height / 2, r: 6, "data-gesture": "link", "data-port": port, class: "gantt-link-target",
        "aria-hidden": "true",
      }));
    }
    window.GanttGroups.render(host, rows);
    window.GanttDependencies.render(chart, dependencies, id => current(id)?.title || id);
    list.style.height = `${chart.$container.clientHeight}px`;
    if (previous) { chart.$container.scrollLeft = previous.left; chart.$container.scrollTop = previous.top; }
    window.GanttGroups.syncRows(list, chart.$container);
    if (selected && current(selected)) { if (!selectedIds.size) selectedIds.add(selected); choose(selected, false, false, true); }
    restoreFocus();
  }

  function cleanupPanel(target, restore = true) {
    if (!target) return;
    window.GovActionUI.dispose(target);
    target.remove();
    if (dialog === target) dialog = null;
    if (restore) {
      const origin = panelOrigin;
      panelOrigin = null;
      if (origin?.isConnected) origin.focus({ preventScroll: true });
      else host?.focus({ preventScroll: true });
    }
  }
  function closePanel(restore = true) {
    if (!dialog) return;
    const currentDialog = dialog;
    currentDialog.dataset.restoreFocus = restore ? "1" : "0";
    if (currentDialog.open) currentDialog.close();
    else cleanupPanel(currentDialog, restore);
  }
  function panel(title) {
    if (!dialog || !dialog.contains(document.activeElement)) {
      panelOrigin = document.activeElement;
    }
    closePanel(false);
    const nextDialog = node("dialog", null, { class: "ui-dialog gantt-editor-dialog", "aria-labelledby": "gantt-panel-title" });
    dialog = nextDialog;
    nextDialog.append(node("h3", title, { id: "gantt-panel-title" }));
    const content = node("div", null); nextDialog.append(content);
    nextDialog.addEventListener("cancel", event => { event.preventDefault(); if (!busy) closePanel(); });
    nextDialog.addEventListener("click", event => { if (busy && event.target === nextDialog) event.stopPropagation(); });
    nextDialog.addEventListener("close", () => cleanupPanel(nextDialog, nextDialog.dataset.restoreFocus !== "0"));
    root.append(nextDialog); nextDialog.showModal();
    return content;
  }
  function field(form, label, name, value = "", choices = null) {
    const wrap = node("label", null, { class: "gantt-editor-field" }); wrap.append(node("span", label));
    const input = node(choices ? "select" : "input", null, { name, class: "ui-input" });
    if (choices) for (const choice of choices) input.append(node("option", choice.label, { value: choice.id }));
    else input.type = ["start", "end", "earliest_start", "deadline"].includes(name) ? "date" : ["lag", "working_duration"].includes(name) ? "number" : "text";
    input.value = value ?? ""; wrap.append(input); form.append(wrap); return input;
  }
  function draftActions(task) {
    return (task.capabilities.transitions || []).filter(option => option.allowed && option.target_status !== task.status);
  }
  async function taskPanel(id = null, initialDay = null) {
    if (busy) return;
    let simulationNotice = "";
    if (id && operations().some(op => ["transition", "assign", "dependency", "remove_dependency"].includes(op.type))) {
      busy = true; controls();
      try {
        const result = await request(toolbar.dataset.simulateUrl, {version: base.version, operations: operations()});
        if (result.conflicts.length) { simulationNotice = result.conflicts.join(" "); say(simulationNotice); }
        else {
          previewChanges = result.changes;
          previewTransitions = result.transitions || {};
          derive();
        }
      } catch (error) { simulationNotice = error.message; say(error.message); }
      finally { busy = false; controls(); }
    }
    const task = id ? current(id) : null;
    if (!task && !base.can_create) { say(gettext("You are not allowed to create tasks in this project.")); return; }
    if (task) { selected = id; if (!selectedIds.has(id)) selectedIds = new Set([id]); }
    const content = panel(task ? gettext("Edit task") : gettext("New task"));
    const form = node("form", null, { "data-client-only": "true" }); content.append(form);
    if (simulationNotice) form.append(node("p", simulationNotice, { role: "alert", class: "project-text-overdue" }));
    if (!task) {
      const unplanned = tasks.filter(item => !item.start || !item.end);
      if (unplanned.length) {
        const picker = field(form, gettext("Or program existing task"), "existing", "", [{ id: "", label: gettext("Create new") }, ...unplanned.map(item => ({ id: item.id, label: item.title }))]);
        picker.addEventListener("change", () => { if (picker.value) taskPanel(picker.value); });
      }
    }
    const title = field(form, gettext("Title"), "title", task?.title || ""); title.required = true; title.maxLength = 240;
    const start = field(form, gettext("Start"), "start", task?.start || initialDay || defaultDay()); start.required = true;
    const end = field(form, gettext("End"), "end", task?.end || initialDay || start.value); end.required = true;
    for (const input of [start, end]) { input.min = base.start;  }
    const mode = field(form, gettext("Scheduling mode"), "scheduling_mode", task?.scheduling_mode || base.default_scheduling_mode || "AUTO", [{id:"MANUAL",label:gettext("Manual")},{id:"AUTO",label:gettext("Automatic")}]);
    const duration = field(form, gettext("Duration (working days)"), "working_duration", task?.working_duration ?? ""); duration.min = task?.type === "MILESTONE" ? 0 : 1;
    const earliest = field(form, gettext("Start no earlier than"), "earliest_start", task?.earliest_start || "");
    const deadline = field(form, gettext("Deadline"), "deadline", task?.deadline || "");
    form.append(node("p", gettext("Automatic start edits set an earliest-start constraint; finish edits change working duration. Deadlines warn without fixing dates."), {class:"ui-hint"}));
    if (task) for (const input of [mode,duration,earliest,deadline]) input.disabled = !canDates(task) || task.source_managed;
    const eligibleUsers = assignmentUsers(task);
    const userChoices = [{ id: "", label: gettext("Task pool") }, ...eligibleUsers];
    if (task?.assignee != null && !eligibleUsers.some(user => String(user.id) === String(task.assignee))) {
      userChoices.push({ id: task.assignee, label: task.assignee_name || String(task.assignee) });
    }
    const assignee = field(form, gettext("Owner"), "assignee", task ? (task.assignee ?? "") : base.actor, userChoices);
    const reason = field(form, gettext("Justification (when required)"), "justification"); reason.maxLength = 4000;
    let type, parent, role, capability, criteria, action, templateSelect;
    const templatesById = Object.fromEntries((base.task_templates || []).map(item => [item.id, item]));
    if (!task) {
      type = field(form, gettext("Type"), "structure_type", "ACTIVITY", [{ id: "ACTIVITY", label: gettext("Task") }, { id: "MILESTONE", label: gettext("Milestone") }]);
      // Only milestones may last zero working days (scheduling.normalize_task).
      type.addEventListener("change", () => { duration.min = type.value === "MILESTONE" ? 0 : 1; });
      const parents = tasks.filter(item => item.type !== "MILESTONE" && !item.source_managed && !["DONE", "CANCELLED"].includes(item.status));
      const deliveries = parents.filter(item => item.structure_role === "DELIVERY");
      parent = field(form, gettext("Parent item"), "parent", base.approach !== "SCRUM" && deliveries.length === 1 ? deliveries[0].id : "", [{ id: "", label: gettext("Select") }, ...parents.map(item => ({ id: item.id, label: item.title }))]);
      parent.required = base.approach !== "SCRUM";
      form.append(node("p", gettext("For simple steps of a task, prefer the checklist. Subtasks remain available."), { class: "ui-hint" }));
      type.addEventListener("change", () => {
        for (const option of parent.options) {
          const candidate = current(option.value);
          option.disabled = !!candidate && type.value === "MILESTONE" && candidate.type !== "PACKAGE";
        }
        if (parent.selectedOptions[0]?.disabled) parent.value = "";
      });
      role = field(form, gettext("Required role (task pool)"), "required_role", "", [{ id: "", label: gettext("None") }, ...base.roles]);
      capability = field(form, gettext("Required permission (task pool)"), "required_capability", "", [{ id: "", label: gettext("None") }, ...base.capabilities]);
      criteria = field(form, gettext("Acceptance criteria"), "acceptance_criteria");
      const activeTemplates = (base.task_templates || []).filter(item => item.active);
      if (activeTemplates.length) templateSelect = field(form, gettext("Task template"), "template", "", [{ id: "", label: gettext("No template") }, ...activeTemplates.map(item => ({ id: item.id, label: item.name }))]);
      type.addEventListener("change", () => { end.disabled = type.value === "MILESTONE"; if (end.disabled) end.value = start.value; });
      start.addEventListener("change", () => { if (type.value === "MILESTONE") end.value = start.value; });
    } else {
      title.disabled = !canEdit(task);
      assignee.disabled = task.source_managed || ["DONE", "CANCELLED"].includes(task.status) || !task.capabilities.assign;
      start.disabled = end.disabled = !canDates(task);
      if (task.type === "MILESTONE") { end.disabled = true; start.addEventListener("change", () => { end.value = start.value; }); }
      action = field(form, gettext("Change status"), "action", "", [{ id: "", label: gettext("Keep status") }, ...draftActions(task).map(option => ({ id: option.target_status, label: option.label }))]);
      for (const option of task.capabilities.transitions || []) if (!option.allowed) form.append(node("p", `${option.label}: ${option.reason}`));
      content.append(button(gettext("Dependencies"), () => dependencyPanel(id), "link"));
      if (!canDates(task)) form.append(node("p", task.capabilities.reason || gettext("Dates unavailable for this task.")));
    }
    // The project's fields, then those of the task's template (chosen here for a new task).
    const customBox = node("div"); form.append(customBox);
    let customFields = [];
    const updateCustomRequirements = () => {
      const changed = customFields.some(({ input, initial }) => !input.disabled && input.value !== initial);
      for (const { definition, input } of customFields) input.required = definition.required && (!task || changed);
    };
    const renderCustomFields = () => {
      customBox.replaceChildren();
      const templateId = task ? task.template : templateSelect?.value;
      customFields = [...(base.custom_fields || []), ...(templatesById[templateId]?.custom_fields || [])].map(definition => {
        const stored = task?.custom_values?.[definition.key];
        const value = Array.isArray(stored) ? stored.join(", ") : stored ?? "";
        const choices = definition.type === "CHOICE" ? [{ id: "", label: "—" }, ...definition.options.map(option => ({ id: option, label: option }))] : null;
        const input = field(customBox, definition.label, `cf_${definition.key}`, value, choices);
        if (definition.type === "NUMBER") { input.type = "number"; input.step = "any"; }
        if (definition.type === "DATE") input.type = "date";
        if (definition.type === "TEXT") input.maxLength = 500;
        if (definition.type === "LABELS") input.placeholder = gettext("Separate labels with commas.");
        // Existing tasks may predate a required field. Status-only edits keep their values unchanged.
        input.required = !task && definition.required;
        input.disabled = !!task && !canEdit(task);
        input.addEventListener("input", updateCustomRequirements);
        input.addEventListener("change", updateCustomRequirements);
        return { definition, input, initial: input.value };
      });
    };
    renderCustomFields();
    let templateCriteria = "";
    templateSelect?.addEventListener("change", () => {
      renderCustomFields();
      // Replace the criteria the previous template filled in; keep what the user wrote.
      if (criteria.value === templateCriteria) criteria.value = templateCriteria = templatesById[templateSelect.value]?.acceptance_criteria || "";
    });
    const error = node("p", "", { role: "alert", class: "project-text-overdue" }); form.append(error);
    form.append(node("button", gettext("Add to draft"), { type: "submit", class: "ui-button ui-button-primary" }), button(gettext("Close"), closePanel, "close"));
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (busy) return;
      const batch = [];
      const customChanged = customFields.some(({ input, initial }) => !input.disabled && input.value !== initial);
      const customValues = Object.fromEntries(customFields.map(({ definition, input }) => [definition.key, input.value]));
      if (!task || (canDates(task) && (start.value !== task.start || end.value !== task.end))) {
        if (start.value > end.value) { error.textContent = gettext("Report ordered dates on business days."); return; }
      }
      let createdRef = null;
      if (!task) {
        if (base.approach !== "SCRUM" && !assignee.value && !role.value && !capability.value) { error.textContent = gettext("Select an assignee or an assignment requirement."); return; }
        if (role.value && capability.value) { error.textContent = gettext("Select either a required role or a required permission."); return; }
        createdRef = `new:${nextRef + 1}`;
        batch.push({ type: "create", ref: createdRef, title: title.value, start: start.value, end: end.value,
          structure_type: type.value, parent: parent.value || null, assignee: assignee.value ? Number(assignee.value) : null,
          required_role: role.value || null, required_capability: capability.value || null, acceptance_criteria: criteria.value, ...(customFields.length ? {custom_values:customValues} : {}), ...(templateSelect?.value ? {template:templateSelect.value} : {}), scheduling_mode: mode.value, ...(duration.value === "" ? {} : {working_duration:Number(duration.value)}), ...(earliest.value ? {earliest_start:earliest.value} : {}), deadline:deadline.value || null });
      } else {
        if (!title.disabled && (title.value !== task.title || customChanged)) batch.push({ type: "update", ref: id, title: title.value, ...(customChanged ? {custom_values:customValues} : {}) });
        if (!start.disabled && (start.value !== task.start || end.value !== task.end)) batch.push({ type: "dates", ref: id, start: start.value, end: end.value });
        const scheduling = {scheduling_mode:mode.value, working_duration:duration.value === "" ? null : Number(duration.value), earliest_start:earliest.value || null, deadline:deadline.value || null};
        const edited = Object.fromEntries(Object.entries(scheduling).filter(([key,value]) => value !== (task[key] ?? null)));
        if (!mode.disabled && Object.keys(edited).length) batch.push({type:"scheduling",ref:id,...edited});
        if (!assignee.disabled && String(assignee.value) !== String(task.assignee ?? "")) batch.push({ type: "assign", ref: id, assignee: assignee.value ? Number(assignee.value) : null, justification: reason.value });
        if (action.value) batch.push({ type: "transition", ref: id, target_status: action.value, justification: reason.value });
        if (batch.some(op => (op.type === "assign" && op.assignee === null) || (op.type === "transition" && task.capabilities.transitions?.find(option => option.target_status === op.target_status)?.reason_required)) && !reason.value.trim()) { error.textContent = gettext("Please state the justification for the action."); return; }
      }
      if (batch.length && operations().length + batch.length > 200) {
        error.textContent = gettext("The draft has reached the limit of changes. Apply or undo changes before continuing.");
        return;
      }
      if (createdRef) {
        nextRef++;
        for (let ancestor = current(parent.value); ancestor; ancestor = current(ancestor.parent)) {
          collapsed.delete(ancestor.id);
        }
      }
      closePanel(!createdRef);
      if (push(batch) && createdRef) {
        panelOrigin = null;
        choose(createdRef);
        const bar = host.querySelector(`.bar-wrapper[data-id="${createdRef}"]`);
        (bar || host).focus();
      }
    });
  }

  function dependencyPanel(id, depId = null, successorId = null, remove = false) {
    if (busy) return;
    const dep = dependencies.find(item => item.id === depId);
    const content = panel(dep ? gettext("Edit dependency") : gettext("Dependencies"));
    const form = node("form", null, { "data-client-only": "true" }); content.append(form);
    const choices = tasks.filter(task => !isGroup(task) && task.start && task.end).map(task => ({ id: task.id, label: task.title }));
    const external = dep && !current(dep.predecessor);
    const predecessorChoices = external ? [{ id: dep.predecessor, label: dep.predecessor_title || base.dependencies.find(item => item.id === dep.id)?.predecessor_title || gettext("External predecessor") }, ...choices] : choices;
    const predecessor = field(form, gettext("Predecessor"), "predecessor", dep?.predecessor || id, predecessorChoices);
    const successor = field(form, gettext("Successor"), "successor", dep?.successor || successorId || "", [{ id: "", label: gettext("Select") }, ...choices.filter(choice => !current(choice.id).source_managed || current(choice.id).process_step)]);
    if (external) { predecessor.disabled = true; successor.disabled = true; }
    const dependencyType = field(form, gettext("Type of dependency"), "dependency_type", dep?.dependency_type || "FS", [{ id: "FS", label: gettext("FS · Finish → Start") }, { id: "SS", label: gettext("SS · Start → Start") }, { id: "FF", label: gettext("FF · Finish → Finish") }, { id: "SF", label: gettext("SF · Start → Finish") }]);
    const lag = field(form, gettext("Lead / lag (working days)"), "lag", dep?.lag || 0); lag.min = -3650; lag.max = 3650; lag.required = true;
    const lagHelp = node("p", gettext("Whole working days in the successor project calendar. Negative values are lead time; positive values are lag. Execution restrictions still require recorded actual events."), {id:"gantt-lag-help", class:"ui-hint"}); form.append(lagHelp); lag.setAttribute("aria-describedby",lagHelp.id);
    const reason = field(form, gettext("Justification of the change/removal"), "justification"); reason.required = !!dep;
    const error = node("p", "", { role: "alert", class: "project-text-overdue" }); form.append(error);
    const commit = deleting => {
      if (busy) return;
      if (dep && !(deleting && draftLink(dep.id)) && !reason.value.trim()) { error.textContent = gettext("Please state the justification."); return; }
      if (!deleting && (!successor.value || predecessor.value === successor.value)) { error.textContent = gettext("Select two different tasks."); return; }
      if (operations().length + 1 > 200) {
        error.textContent = gettext("The draft has reached the limit of changes. Apply or undo changes before continuing.");
        return;
      }
      const op = deleting ? { type: "remove_dependency", ref: dep.id, justification: reason.value } : {
        type: "dependency", ref: dep?.id || `link:${++nextRef}`, predecessor: predecessor.value, successor: successor.value, dependency_type: dependencyType.value, lag: Number(lag.value), justification: reason.value,
      };
      closePanel(); selectedLink = null; linking = null; push([op]);
    };
    form.append(node("button", remove ? gettext("Maintain and edit connection") : gettext("Add to draft"), { type: "submit", class: "ui-button ui-button-primary" }));
    form.addEventListener("submit", event => { event.preventDefault(); commit(false); });
    if (dep) form.append(button(gettext("Remove link from draft"), () => commit(true)));
    form.append(button(gettext("Close"), closePanel, "close"));
    if (!dep) {
      content.append(node("h4", gettext("Existing links")));
      for (const item of dependencies.filter(item => item.predecessor === id || item.successor === id)) {
        content.append(button(interpolate(gettext("%(value0)s → %(value1)s (%(value2)s · %(value3)s)"), {value0: current(item.predecessor)?.title || item.predecessor_title, value1: current(item.successor)?.title || item.successor_title, value2: item.dependency_type || "FS", value3: lagText(item.lag)}, true), () => dependencyPanel(id, item.id)));
      }
    }
  }

  async function request(url, data) {
    const response = await fetch(url, { method: data ? "POST" : "GET", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
      ...(data ? { body: JSON.stringify(data) } : {}),
    }).catch(() => { throw new Error(gettext("Unable to complete the request. Try again.")); });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const texts = value => value && typeof value === "object" ? Object.values(value).flatMap(texts) : [String(value)];
      const error = new Error(payload ? texts(payload).join(" · ") : gettext("Unable to complete the request. Try again."));
      error.status = response.status; throw error;
    }
    if (!payload || typeof payload !== "object") throw new Error(gettext("Invalid response from the server. Check your session before trying again."));
    return payload;
  }
  function viewState() {
    if (!active) {
      const container = $(".gantt-container");
      const rows = [...root.querySelectorAll("[data-gantt-row].is-selected")];
      const ids = rows.map(row => row.dataset.ganttRow);
      return { scale: $("[data-gantt-scale]").value,
        collapsed: [...root.querySelectorAll("[data-hierarchy-toggle][aria-expanded=false]")].map(button => button.dataset.hierarchyToggle),
        left: container?.scrollLeft || 0, top: container?.scrollTop || 0,
        selected: root.querySelector("[data-gantt-row].is-active")?.dataset.ganttRow || ids.at(-1) || null, selectedIds: ids };
    }
    return { scale: scale?.value || $("[data-gantt-scale]").value, collapsed: [...collapsed], left: chart?.$container.scrollLeft || 0, top: chart?.$container.scrollTop || 0, selected, selectedIds: [...selectedIds] };
  }
  document.addEventListener("project-view-save", () => {
    try { sessionStorage.setItem(storageKey, JSON.stringify(viewState())); } catch { /* Session storage may be disabled. */ }
  });
  function reloadSaved() {
    try { sessionStorage.setItem(storageKey, JSON.stringify(viewState())); } catch { /* The saved data remains valid when browser storage is unavailable. */ }
    history = []; future = []; window.location.reload();
  }
  const recalculateButton = button(gettext("Recalculate schedule"), recalculate);
  recalculateButton.dataset.ganttRecalculate = "";
  $("[data-gantt-edit-actions]", toolbar).append(recalculateButton);

  function acceptPreview(result) {
    // A no-op recalculation can clear the server's stale-schedule warning and update the version.
    if (result.version) base.version = result.version;
    reviewToken = result.token;
    previewChanges = result.changes; previewTransitions = result.transitions || {}; derive(); draw();
  }

  function noChanges() {
    reviewToken = null;
    if (operations().every(op => op.type === "recalculate")) {
      history = []; future = [];
      document.querySelectorAll("[data-schedule-recalculation-warning]").forEach(element => element.remove());
      return gettext("The schedule is already up to date. No items need to change.");
    }
    return gettext("The draft does not change any items. There is nothing to apply.");
  }

  async function recalculate() {
    if (busy) return;
    if (operations().at(-1)?.type !== "recalculate" && !push([{type:"recalculate", ref:base.project || "schedule"}])) return;
    busy = true; controls(); say(gettext("Recalculating schedule..."));
    try {
      const result = await request(toolbar.dataset.simulateUrl, { version: base.version, operations: operations() });
      acceptPreview(result);
      if (result.conflicts.length) say(result.conflicts.join(" · "));
      else if (!result.changes.length) say(noChanges());
      else say(interpolate(ngettext("%(value0)s item would change. Review before applying.", "%(value0)s items would change. Review before applying.", result.changes.length), {value0: result.changes.length}, true));
      if (result.warnings?.length) say(`${message.textContent} ${result.warnings.join(" · ")}`);
    } catch (error) { say(error.message); }
    finally { busy = false; controls(); }
  }

  async function review() {
    if (busy || !history.length) return;
    busy = true; controls(); say(gettext("Reviewing changes and dependencies..."));
    try {
      const result = await request(toolbar.dataset.simulateUrl, { version: base.version, operations: operations() });
      acceptPreview(result);
      const content = panel(gettext("Review Gantt changes"));
      for (const warning of result.warnings || []) content.append(node("p", warning, {class:"ui-alert ui-alert-warning"}));
      if (result.conflicts.length) {
        for (const conflict of result.conflicts) content.append(node("p", conflict, { role: "alert", class: "project-text-overdue" }));
      } else if (!result.changes.length) {
        const text = noChanges();
        content.append(node("p", text, {role: "status"}), button(gettext("Back to draft"), closePanel, "back"));
        say(text);
        return;
      } else {
        content.append(node("p", interpolate(gettext("%(value0)s affected items. Includes indirect changes and items outside the current filters."), {value0: result.changes.length}, true)));
        const table = node("table", null, { class: "ui-table" });
        const head = node("tr", null); for (const title of [gettext("Item"), gettext("Before"), gettext("After")]) head.append(node("th", title));
        const thead = node("thead", null); thead.append(head); table.append(thead);
        const body = node("tbody", null);
        const describe = (value, kind) => {
          if (!value) return gettext("Does not exist");
          if (kind === "calendar") return `${dayText(value.date)} · ${value.label} · ${value.working ? gettext("Working day") : gettext("Non-working day")}`;
          if (kind === "dependency") return interpolate(gettext("%(value0)s → %(value1)s · %(value2)s · %(value3)s"), {value0: current(value.predecessor)?.title || base.tasks.find(task => task.id === value.predecessor)?.title || value.predecessor, value1: current(value.successor)?.title || value.successor, value2: value.dependency_type || "FS", value3: lagText(value.lag)}, true);
          const type = value.structure_label;
          const scheduling = [{MANUAL: gettext("Manual"), AUTO: gettext("Automatic")}[value.scheduling_mode] || value.scheduling_mode, value.working_duration != null && value.type !== "PACKAGE" && value.structure_type !== "PACKAGE" && lagText(value.working_duration), value.earliest_start && `${gettext("Start no earlier than")}: ${dayText(value.earliest_start)}`, value.deadline && `${gettext("Deadline")}: ${dayText(value.deadline)}`].filter(Boolean).join(" · ");
          const parent = value.parent ? current(value.parent)?.title || base.tasks.find(task => task.id === value.parent)?.title : null;
          const requirement = base.roles.find(item => item.id === value.required_role)?.label || base.capabilities.find(item => item.id === value.required_capability)?.label;
          const custom = (base.custom_fields || []).map(definition => {
            const stored = value.custom_values?.[definition.key];
            return stored == null || stored === "" ? null : `${definition.label}: ${Array.isArray(stored) ? stored.join(", ") : stored}`;
          }).filter(Boolean).join(" · ");
          return [value.title, type, scheduling, parent && interpolate(gettext("Parent: %(parent)s"), {parent}, true), `${dayText(value.start) || gettext("No start date")} → ${dayText(value.end) || gettext("No end date")}`, labels[value.status], value.assignee_name || (value.required_role || value.required_capability ? gettext("Task pool") : gettext("Unassigned")), requirement, value.acceptance_criteria && interpolate(gettext("Acceptance: %(criteria)s"), {criteria: value.acceptance_criteria}, true), custom].filter(Boolean).join(" · ");
        };
        for (const change of result.changes) {
          const row = node("tr", null);
          row.append(node("td", `${change.kind === "dependency" ? gettext("Dependency") : change.title}${change.indirect ? gettext(" (indirect impact)") : ""}`), node("td", describe(change.before, change.kind)), node("td", describe(change.after, change.kind)));
          body.append(row);
        }
        table.append(body); content.append(table);
        const apply = button(gettext("Apply all changes"), async () => {
          if (busy || !reviewToken) return;
          busy = true; controls(); apply.disabled = true; back.disabled = true; say(gettext("Applying changes..."));
          try { const result = await request(toolbar.dataset.applyUrl, { token: reviewToken }); selected = result.ids?.[selected] || selected; selectedIds = new Set([...selectedIds].map(id => result.ids?.[id] || id)); reloadSaved(); }
          catch (error) {
            reviewToken = null;
            content.append(node("p", error.message, { role: "alert", class: "project-text-overdue" }));
            say(gettext("Unable to confirm application. Draft has been preserved; review again."));
          } finally { busy = false; controls(); back.disabled = false; }
        });
        content.append(apply);
      }
      const back = button(gettext("Back to draft"), closePanel, "back"); content.append(back);
      say(result.conflicts.length ? gettext("Correct the conflicts to apply.") : gettext("Review ready. Check the impacts before applying."));
    } catch (error) {
      say(error.message);
      const content = panel(gettext("Unable to review"));
      content.append(node("p", error.message, { role: "alert" }));
      if (error.status === 409) content.append(button(gettext("Update base and review again"), async () => {
        if (busy) return;
        busy = true; controls();
        try {
          const fresh = await request(toolbar.dataset.dataUrl);
          if (!fresh.can_edit) throw new Error(fresh.reason);
          const previous = clone(base);
          Object.assign(base, fresh); reviewToken = null; previewChanges = []; previewTransitions = {};
          try { derive(); } catch (error) { Object.assign(base, previous); derive(); throw error; }
          draw(); closePanel();
          say(gettext("Updated base. Review again to compare your draft with current data."));
        } catch (failure) {
          say(failure.message);
          content.append(node("p", failure.message, { role: "alert", class: "project-text-overdue" }));
        }
        finally { busy = false; controls(); }
      }));
      content.append(button(gettext("Back to draft"), closePanel, "back"));
    } finally { busy = false; controls(); }
  }

  // Use the renderer's date-to-position calculation, including its monthly scale.
  function xForDay(value) {
    const bar = chart.bars[0], savedDate = bar.task._start, savedX = bar.x;
    bar.task._start = date(value); bar.task._start.setHours(0, 0, 0, 0);
    bar.compute_x(); const x = bar.x;
    bar.task._start = savedDate; bar.x = savedX;
    return x;
  }
  function dayAtX(x) {
    const from = date(base.start), end = date(base.end);
    let low = 0, high = Math.round((end - from) / 86400000);
    while (low < high) { const middle = Math.floor((low + high) / 2); if (xForDay(add(base.start, middle)) < x) low = middle + 1; else high = middle; }
    const candidate = add(base.start, low), previous = add(candidate, -1);
    return low && Math.abs(xForDay(previous) - x) < Math.abs(xForDay(candidate) - x) ? previous : candidate;
  }
  function proposeDates(task, start, end) {
    if (start < base.start || end > base.end || start > end) { say(gettext("The period should be in the project and the end cannot precede the beginning.")); return; }
    if (task.start !== start || task.end !== end) push([{ type: "dates", ref: task.id, start, end }]);
  }
  function connectionEdges(destinations) {
    const edges = [], seen = new Set(dependencies.map(dep => `${dep.predecessor}/${dep.successor}/${dep.dependency_type || "FS"}`));
    let ignored = 0;
    for (const destination of destinations) for (const origin of connection.origins) {
      const type = connection.port + destination.port, identity = `${origin}/${destination.id}/${type}`;
      if (origin === destination.id || seen.has(identity)) { ignored++; continue; }
      seen.add(identity); edges.push({ predecessor: origin, successor: destination.id, dependency_type: type, lag: 0 });
    }
    return { edges, ignored };
  }
  function connectionFeedback() {
    const { edges, ignored } = connectionEdges(connection.destinations);
    window.GanttDependencies.render(chart, edges, id => current(id)?.title || id, true);
    for (const wrapper of host.querySelectorAll(".bar-wrapper")) {
      wrapper.classList.toggle("is-link-destination", connection.destinations.some(item => item.id === wrapper.dataset.id));
      for (const port of wrapper.querySelectorAll("[data-port]")) port.classList.toggle("is-link-destination", connection.destinations.some(item => item.id === wrapper.dataset.id && item.port === port.dataset.port));
    }
    say(interpolate(gettext("Click destinations; release Ctrl to add; Escape cancels · %(value0)s relationships · %(value1)s ignored (self-links or duplicates)."), {value0: edges.length, value1: ignored}, true));
  }
  function beginConnection(origins, port) {
    const groups = origins.map(current).filter(isGroup);
    if (groups.length) { say(interpolate(gettext("Uncheck the parent tasks: %(value0)s."), {value0: groups.map(task => task.title).join(", ")}, true)); return false; }
    if (origins.some(id => current(id)?.capabilities.dependencies === false || !current(id).start || !current(id).end)) { say(gettext("One of the origins does not allow links or does not have full dates.")); return false; }
    connection = { origins: [...origins], port, destinations: [] };
    root.classList.add("gantt-is-connecting"); connectionFeedback(); return true;
  }
  function toggleDestination(id, port) {
    const index = connection.destinations.findIndex(item => item.id === id && item.port === port);
    if (index >= 0) { connection.destinations.splice(index, 1); connectionFeedback(); return true; }
    const task = current(id);
    // A process step may wait for a project task; the review reports what the server refuses (its own steps, loops).
    if (!task || isGroup(task) || (task.source_managed && !task.process_step) || task.capabilities.dependencies === false || !task.start || !task.end) { say(gettext("Destination refused: Select a project task with permission, full dates and no external origin.")); return false; }
    const candidates = [...connection.destinations, { id, port }];
    const { edges } = connectionEdges(candidates);
    const graph = new Map();
    for (const dep of [...(base.dependency_graph || []), ...dependencies, ...edges]) { if (!graph.has(dep.predecessor)) graph.set(dep.predecessor, []); graph.get(dep.predecessor).push(dep.successor); }
    const visiting = new Set(), visited = new Set();
    const cyclic = id => { if (visiting.has(id)) return true; if (visited.has(id)) return false; visiting.add(id); if ((graph.get(id) || []).some(cyclic)) return true; visiting.delete(id); visited.add(id); return false; };
    if ([...graph.keys()].some(cyclic)) { say(interpolate(gettext("Destination refused: %(value0)s would cause a cycle. Previous destinations were maintained."), {value0: task.title}, true)); return false; }
    if (operations().length + edges.length > 200) { say(gettext("Destination refused: the set exceeds the limit of 200 draft changes.")); return false; }
    connection.destinations = candidates; connectionFeedback(); return true;
  }
  function endConnection(commit = false) {
    if (!connection) return;
    const { edges, ignored } = connectionEdges(connection.destinations);
    connection = null; root.classList.remove("gantt-is-connecting");
    host.querySelector(".gantt-provisional-links")?.remove();
    root.querySelector('[data-gantt-dependency-list="preview"]')?.remove();
    host.querySelectorAll(".is-link-destination").forEach(item => item.classList.remove("is-link-destination"));
    if (commit && edges.length) push(edges.map(edge => ({ type: "dependency", ref: `link:${++nextRef}`, ...edge })));
    say(commit ? interpolate(gettext("%(value0)s relations added to the draft; %(value1)s ignored. Ctrl + click to select."), {value0: edges.length, value1: ignored}, true) : gettext("Connections cancelled. Selection preserved."));
  }
  function cancelPointer() {
    endConnection(false);
    if (!pointer) return;
    pointer = null; linking = null; host.querySelector(".gantt-drag-preview")?.remove(); say(gettext("Interaction cancelled."));
  }
  function linkPreview(event) {
    const origin = [...host.querySelectorAll(".bar-wrapper")].find(element => element.dataset.id === pointer.id)?.querySelector(`[data-port="${pointer.port}"]`);
    if (!origin) return;
    const x1 = Number(origin.getAttribute("cx")), y1 = Number(origin.getAttribute("cy"));
    const x2 = x1 + event.clientX - pointer.clientX, y2 = y1 + event.clientY - pointer.clientY;
    const angle = Math.atan2(y2 - y1, x2 - x1), head = [-0.5, 0.5].map(turn => `L ${x2 - 8 * Math.cos(angle + turn)} ${y2 - 8 * Math.sin(angle + turn)} M ${x2} ${y2} `).join("");
    let preview = host.querySelector(".gantt-drag-preview");
    if (!preview) { preview = svg("path", { class: "gantt-drag-preview gantt-link-preview", fill: "none" }); chart.$svg.append(preview); }
    preview.setAttribute("d", `M ${x1} ${y1} L ${x2} ${y2} ${head}`);
  }
  function bindPointer() {
    host.addEventListener("pointerdown", event => {
      if (busy || event.button !== 0) return;
      const wrapper = event.target.closest(".bar-wrapper");
      if (!wrapper) return;
      const task = current(wrapper.dataset.id);
      const gesture = event.target.dataset.gesture;
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault(); event.stopPropagation(); host.focus({ preventScroll: true });
        if (gesture === "link") {
          if (connection) toggleDestination(task.id, event.target.dataset.port);
          else if (selectedIds.has(task.id)) beginConnection([...selectedIds], event.target.dataset.port);
          else say(gettext("Select the Ctrl+click bar before choosing the source node."));
        } else if (!connection) choose(task.id, false, true);
        return;
      }
      if (connection) { event.preventDefault(); return; }
      choose(task.id);
      if (!gesture || (gesture !== "link" && !canDates(task))) return;
      if (gesture === "link" && task.capabilities.dependencies === false) { event.preventDefault(); say(gettext("This task does not allow editing dependencies.")); return; }
      event.preventDefault(); event.stopPropagation(); host.focus({ preventScroll: true });
      pointer = { id: task.id, gesture, port: event.target.dataset.port, clientX: event.clientX, clientY: event.clientY, start: task.start, end: task.end, next: null };
      if (gesture === "link") { linking = task.id; say(gettext("Drag to the start or end node of the successor. Escape cancels.")); }
    }, true);
    window.addEventListener("pointermove", event => {
      if (!pointer || busy) return;
      if (pointer.gesture === "link") { linkPreview(event); return; }
      const task = current(pointer.id), dx = event.clientX - pointer.clientX;
      if (Math.abs(dx) < 3) return;
      const direction = dx >= 0 ? 1 : -1;
      let start = pointer.start, end = pointer.end;
      if (pointer.gesture === "move") {
        start = snap(dayAtX(xForDay(pointer.start) + dx), direction);
        end = task.type === "MILESTONE" ? start : workAdd(start, duration({ start: pointer.start, end: pointer.end }) - 1);
      } else if (pointer.gesture === "left") start = snap(dayAtX(xForDay(pointer.start) + dx), direction);
      else end = snap(dayAtX(xForDay(pointer.end) + dx), direction);
      pointer.next = { start, end };
      say(`${task.title}: ${start} → ${end}`);
      const wrapper = [...host.querySelectorAll(".bar-wrapper")].find(element => element.dataset.id === task.id);
      let ghost = host.querySelector(".gantt-drag-preview");
      if (!ghost) { ghost = svg("rect", { class: "gantt-drag-preview", height: chart.options.bar_height, rx: 2 }); chart.$svg.append(ghost); }
      ghost.setAttribute("x", xForDay(start)); ghost.setAttribute("y", Number(wrapper.querySelector(".bar").getAttribute("y")) - (task.type === "MILESTONE" ? (chart.options.bar_height - 14) / 2 : 0));
      ghost.setAttribute("width", Math.max(3, xForDay(add(end, 1)) - xForDay(start)));
    });
    window.addEventListener("pointerup", event => {
      if (!pointer) return;
      const finished = pointer; pointer = null;
      host.querySelector(".gantt-drag-preview")?.remove();
      if (finished.gesture === "link") {
        const port = document.elementFromPoint(event.clientX, event.clientY)?.closest("[data-port]");
        const target = port?.closest(".bar-wrapper"); linking = null;
        if (target && beginConnection([finished.id], finished.port)) {
          if (toggleDestination(target.dataset.id, port.dataset.port)) endConnection(true);
          else { const reason = message.textContent; endConnection(false); say(reason); }
        } else say(gettext("Link cancelled. Release on a successor node."));
      } else if (finished.next) proposeDates(current(finished.id), finished.next.start, finished.next.end);
    });
    window.addEventListener("keyup", event => { if ((event.key === "Control" || event.key === "Meta") && connection) endConnection(true); });
    window.addEventListener("pointercancel", cancelPointer);
    window.addEventListener("blur", cancelPointer);
    host.addEventListener("focusin", event => {
      const hit = event.target.closest("[data-dependency]");
      if (hit) { selectedLink = hit.dataset.dependency; selected = null; }
      else { const wrapper = event.target.closest(".bar-wrapper"); if (wrapper) choose(wrapper.dataset.id, false, false, selectedIds.has(wrapper.dataset.id)); }
    });
    host.addEventListener("click", event => {
      const hit = event.target.closest("[data-dependency]");
      if (hit) {
        selectedLink = hit.dataset.dependency; selected = null;
        say(gettext("Selected link. Enter to edit; Delete to remove with justification."));
        hit.focus();
      }
    });
    host.addEventListener("dblclick", event => {
      if (busy || event.ctrlKey || event.metaKey || connection || event.target.closest("[data-port]")) { event.preventDefault(); return; }
      const hit = event.target.closest("[data-dependency]");
      if (hit) { dependencyPanel(null, hit.dataset.dependency); return; }
      const wrapper = event.target.closest(".bar-wrapper");
      if (wrapper) taskPanel(wrapper.dataset.id);
      else if (chart && event.target.closest("svg")) taskPanel(null, snap(dayAtX(event.clientX - chart.$svg.getBoundingClientRect().left)));
    });
  }

  function shortcuts(event) {
    if (!active || busy || event.target.closest("input, select, textarea, [contenteditable='true'], [role='separator']")) return;
    if (dialog?.open) { if (event.key === "Escape") { event.preventDefault(); closePanel(); } return; }
    const command = event.ctrlKey || event.metaKey;
    if (command && event.key.toLowerCase() === "z") { event.preventDefault(); undo(event.shiftKey); return; }
    if (command && event.key === "Enter") { event.preventDefault(); review(); return; }
    if (event.key === "Escape") { event.preventDefault(); cancelPointer(); linking = null; say(gettext("Interaction cancelled.")); return; }
    if (event.altKey && ["ArrowLeft", "ArrowRight"].includes(event.key) && selected) {
      event.preventDefault(); const task = current(selected); if (!canDates(task)) { say(task.capabilities.reason || gettext("This task does not allow rescheduling.")); return; }
      const delta = event.key === "ArrowRight" ? 1 : -1;
      if (event.shiftKey && task.type !== "MILESTONE") proposeDates(task, task.start, workAdd(task.end, delta));
      else { const start = workAdd(task.start, delta); proposeDates(task, start, task.type === "MILESTONE" ? start : workAdd(start, duration(task) - 1)); }
      return;
    }
    if (event.altKey || command) return;
    if (["ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault(); const shown = visibleTasks();
      const index = shown.findIndex(task => task.id === selected);
      const target = shown[Math.max(0, Math.min(shown.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)))];
      if (target) { choose(target.id, true); const row = [...list.querySelectorAll("[data-gantt-row]")].find(item => item.dataset.ganttRow === target.id); row?.scrollIntoView({ block: "nearest" }); }
    } else if (event.key === "Enter") {
      if (event.target.closest("button")) return;
      event.preventDefault();
      if (selectedLink) dependencyPanel(null, selectedLink);
      else if (linking && selected && linking !== selected) { const from = linking; linking = null; dependencyPanel(from, null, selected); }
      else if (selected) taskPanel(selected);
    } else if (event.key === "Delete" && selectedLink) {
      event.preventDefault();
      if (draftLink(selectedLink)) { const ref = selectedLink; selectedLink = null; push([{ type: "remove_dependency", ref, justification: "" }]); }
      else dependencyPanel(null, selectedLink, null, true);
    }
    else if (event.key.toLowerCase() === "n") { event.preventDefault(); taskPanel(); }
    else if (event.key.toLowerCase() === "l" && selected && !isGroup(current(selected))) { event.preventDefault(); linking = selected; say(gettext("Select the successor with ↑ / ↓ and press Enter. Escape cancels.")); }
  }
  function undo(redo = false) {
    if (busy) return;
    const from = redo ? future : history, to = redo ? history : future;
    if (!from.length) return;
    to.push(from.pop()); reviewToken = null; previewChanges = []; previewTransitions = {}; derive(); draw(); controls();
    say(draftMessage());
  }
  function startEditing() {
    if (active || !base.can_edit) return;
    active = true;
    collapsed = new Set(root.ganttCollapsedIds || [...root.querySelectorAll("[data-hierarchy-toggle][aria-expanded='false']")].map(element => element.dataset.hierarchyToggle));
    root.classList.add("gantt-is-editing"); root.setAttribute("tabindex", "-1");
    $("[data-gantt-edit]").hidden = true; $("[data-gantt-edit-actions]").hidden = false;
    const replaceControl = selector => {
      const previous = $(selector), replacement = previous.cloneNode(true);
      if (previous instanceof HTMLSelectElement) replacement.value = previous.value;
      window.GovActionUI.dispose(previous); previous.replaceWith(replacement);
      replacement.disabled = false; window.GovActionUI.initialize(replacement);
      return replacement;
    };
    scale = replaceControl("[data-gantt-scale]"); startButton = replaceControl("[data-gantt-start]"); todayButton = replaceControl("[data-gantt-today]");
    const oldContainer = $(".gantt-container");
    const oldScroll = oldContainer ? { left: oldContainer.scrollLeft, top: oldContainer.scrollTop } : null;
    const layout = $(".project-gantt-layout");
    root.ganttCleanup?.();
    list = node("div", null, { class: "project-gantt-list", "data-gantt-list": "", tabindex: "0", role: "region", "aria-label": gettext("Schedule items") });
    host = node("div", null, { id: "project-gantt", tabindex: "0", role: "region", "aria-label": gettext("Graphical schedule editor") });
    layout.replaceChildren(list, host);
    $(".project-timeline-empty")?.remove();
    for (const previous of root.querySelectorAll("[data-hierarchy-all]")) {
      const replacement = previous.cloneNode(true); previous.replaceWith(replacement);
      replacement.addEventListener("click", () => { collapsed = replacement.dataset.hierarchyAll === "collapse" ? new Set(tasks.filter(isGroup).map(task => task.id)) : new Set(); draw(); });
    }
    if (root.ganttZoom) root.ganttZoom.redraw = () => { endConnection(false); draw(); };
    rowWindow = new window.GanttRowWindow(root, () => { selectedIds.clear(); selected = null; draw(); });
    derive(); draw();
    if (oldScroll && chart) { chart.$container.scrollLeft = oldScroll.left; chart.$container.scrollTop = oldScroll.top; }
    scale.addEventListener("change", () => { endConnection(false); draw(); });
    startButton.addEventListener("click", () => chart?.set_scroll_position(visibleTasks().map(task => task.start).sort()[0]));
    todayButton.addEventListener("click", () => chart?.scroll_current());
    bindPointer(); controls(); host.focus(); say(gettext("Active editing · Ctrl + click: multiple selection."));
  }
  $("[data-gantt-edit]").addEventListener("click", startEditing);
  $("[data-gantt-new]").addEventListener("click", () => taskPanel());
  $("[data-gantt-undo]").addEventListener("click", () => undo());
  $("[data-gantt-redo]").addEventListener("click", () => undo(true));
  $("[data-gantt-review]").addEventListener("click", review);
  $("[data-gantt-discard]").addEventListener("click", () => {
    if (busy) return;
    if (!history.length) { reloadSaved(); return; }
    const content = panel(gettext("Discard pending changes?"));
    content.append(node("p", gettext("Changes to this draft will be lost and Gantt will return to display mode.")), button(gettext("Discard and exit"), reloadSaved, "delete"), button(gettext("Continue editing"), closePanel, "edit"));
  });
  $("[data-gantt-help]").addEventListener("click", () => {
    const content = panel(gettext("Gantt shortcuts"));
    content.append(node("p", gettext("Ctrl + click: multiselection · Ctrl + node: link selection; click on destinations and drop Ctrl · ↑ / ↓: select task · Alt + ← / →: move a business day · Alt + Shift + ← / →: adjust termination · Enter: edit selection · N: new task · L: connect to successor · Delete: remove link · Ctrl/Cmd + Z: undo · Ctrl/Cmd + Shift + Z: redo · Ctrl/Cmd + Enter: review · Escape: cancel interaction.")), button(gettext("Close"), closePanel, "close"));
  });
  root.addEventListener("keydown", shortcuts);
  root.addEventListener("gantt-dimensions-change", () => { if (active) draw(); });
  // Links such as "Schedule needs recalculation" open the editor with the recalculation ready to review.
  if (base.can_edit && new URLSearchParams(location.search).has("recalculate")) {
    startEditing(); recalculate();
  }
  window.addEventListener("beforeunload", event => { if (history.length) { event.preventDefault(); event.returnValue = ""; } });
  document.querySelector("[data-project-filters] [data-task-create]")?.addEventListener("click", event => { if (active) { event.preventDefault(); taskPanel(); } });
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null");
    if (saved) {
      sessionStorage.removeItem(storageKey);
      const scaleControl = $("[data-gantt-scale]"); scaleControl.value = saved.scale; scaleControl.dispatchEvent(new Event("change"));
      for (const id of saved.collapsed) [...root.querySelectorAll("[data-hierarchy-toggle]")].find(element => element.dataset.hierarchyToggle === id)?.click();
      if (saved.selected) [...root.querySelectorAll("[data-gantt-locate]")].find(element => element.dataset.ganttLocate === saved.selected)?.click();
      selectedIds = new Set(saved.selectedIds || (saved.selected ? [saved.selected] : [])); selected = saved.selected;
      for (const element of root.querySelectorAll("[data-gantt-row], .bar-wrapper")) {
        const id = element.dataset.ganttRow || element.dataset.id;
        element.classList.toggle("is-selected", selectedIds.has(id));
        element.classList.toggle("is-active", id === selected);
        if (element.classList.contains("bar-wrapper")) element.setAttribute("aria-pressed", String(selectedIds.has(id)));
      }
      if (selectedIds.size) $("[data-gantt-selection]").prepend(node("span", interpolate(gettext("%(value0)s selected · Ctrl + click to select"), {value0: selectedIds.size}, true)));
      const container = $(".gantt-container"); if (container) { container.scrollLeft = saved.left; container.scrollTop = saved.top; }
    }
  } catch { /* View restoration is optional; editing does not depend on browser storage. */ }
})();
