(() => {
  "use strict";
  const source = document.getElementById("project-gantt-editor-data");
  if (!source) return;
  const base = JSON.parse(source.textContent);
  const detailURLs = new Map(JSON.parse(document.getElementById("project-gantt-data").textContent).map(task => [task.id, task.url]));
  const root = document.querySelector(".project-timeline");
  const toolbar = root.querySelector("[data-gantt-editor-toolbar]");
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
  const labels = { TODO: "A fazer", IN_PROGRESS: "Em andamento", WAITING: "Aguardando", BLOCKED: "Bloqueada", DONE: "Concluída", CANCELLED: "Cancelada" };
  const actions = { start: "Iniciar / retomar", wait: "Aguardar", block: "Bloquear", done: "Concluir", cancel: "Cancelar tarefa", reopen: "Reabrir" };
  const targets = { start: "IN_PROGRESS", wait: "WAITING", block: "BLOCKED", done: "DONE", cancel: "CANCELLED", reopen: "TODO" };
  const storageKey = `gantt-view:${base.project}`;
  let active = false, busy = false, selected = null, selectedLink = null, linking = null, pointer = null;
  let selectedIds = new Set(), connection = null;
  let history = [], future = [], tasks = [], dependencies = [], chart = null, reviewToken = null;
  let host, list, scale, startButton, todayButton, dialog;
  let visibleIds = new Set([...root.querySelectorAll("[data-gantt-row]")].map(row => row.dataset.ganttRow));
  const initialVisibleIds = new Set(visibleIds);
  let collapsed = new Set();
  let previewChanges = [], nextRef = 0;
  const operations = () => history.flat();
  const defaultDay = () => {
    const today = key(new Date()), day = today < base.start ? base.start : today > base.end ? base.end : today;
    const next = snap(day); return next <= base.end ? next : snap(day, -1);
  };
  const say = text => { message.textContent = text; };
  const node = (tag, text, attrs = {}) => { const element = document.createElement(tag); if (text !== null) element.textContent = text; for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value); return element; };
  const button = (text, callback) => { const element = node("button", text, { type: "button", class: "btn btn-sm btn-outline-secondary" }); element.addEventListener("click", callback); return element; };
  const svg = (tag, attrs) => { const element = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value); return element; };
  const current = id => tasks.find(task => task.id === id);
  const isGroup = task => task.type === "PACKAGE" || tasks.some(child => child.parent === task.id);
  const canDates = task => !isGroup(task) && !task.source_managed && task.status === "TODO" && task.capabilities.manage;
  const canEdit = task => !task.source_managed && !["DONE", "CANCELLED"].includes(task.status) && task.capabilities.manage;
  const visibleTasks = () => tasks.filter(task => {
    if (!visibleIds.has(task.id) || !task.start || !task.end) return false;
    let parent = current(task.parent);
    while (parent) { if (collapsed.has(parent.id)) return false; parent = current(parent.parent); }
    return true;
  });

  function derive() {
    tasks = clone(base.tasks);
    dependencies = clone(base.dependencies);
    visibleIds = new Set(initialVisibleIds);
    for (const op of operations()) {
      let task = current(op.ref);
      if (op.type === "create") {
        task = { id: op.ref, title: op.title, start: op.start, end: op.end, type: op.structure_type,
          parent: op.parent || null, status: "TODO", assignee: op.assignee, progress: 0, priority: "NORMAL",
          capabilities: clone(base.new_task_capabilities), required_role: op.required_role, required_capability: op.required_capability,
          acceptance_criteria: op.acceptance_criteria || "", source_managed: false };
        tasks.push(task); visibleIds.add(task.id);
      } else if (op.type === "update") task.title = op.title;
      else if (op.type === "dates") { task.start = op.start; task.end = op.end; visibleIds.add(task.id); }
      else if (op.type === "assign") { task.assignee = op.assignee; if (op.assignee === null) task.status = "TODO"; }
      else if (op.type === "transition") task.status = targets[op.action];
      else if (op.type === "dependency") {
        dependencies = dependencies.filter(dep => dep.id !== op.ref);
        dependencies.push({ id: op.ref, predecessor: op.predecessor, successor: op.successor, lag: op.lag, dependency_type: op.dependency_type || base.dependencies.find(dep => dep.id === op.ref)?.dependency_type || "FS" });
      } else if (op.type === "remove_dependency") dependencies = dependencies.filter(dep => dep.id !== op.ref);
    }
    for (const change of previewChanges) if (change.kind === "task" && current(change.id)) Object.assign(current(change.id), change.after);
    const roll = task => {
      const children = tasks.filter(child => child.parent === task.id);
      for (const child of children) roll(child);
      if (!children.length && task.type !== "PACKAGE") {
        task.leaf_total = task.type === "ACTIVITY" && task.status !== "CANCELLED" ? 1 : 0;
        task.leaf_done = task.leaf_total && task.status === "DONE" ? 1 : 0;
        return;
      }
      const live = children.filter(child => child.status !== "CANCELLED");
      task.leaf_total = live.reduce((total, child) => total + child.leaf_total, 0);
      task.leaf_done = live.reduce((total, child) => total + child.leaf_done, 0);
      task.start = live.map(child => child.start).filter(Boolean).sort()[0] || null;
      task.end = live.map(child => child.end).filter(Boolean).sort().at(-1) || null;
      task.status = children.length && !live.length ? "CANCELLED" : live.length && live.every(child => child.status === "DONE") ? "DONE" : live.some(child => child.status !== "TODO") ? "IN_PROGRESS" : "TODO";
    };
    tasks.filter(task => !current(task.parent)).forEach(roll);
    for (const task of tasks) {
      task.assignee_name = base.users.find(user => String(user.id) === String(task.assignee))?.label || (task.assignee ? task.assignee_name : "Fila de tarefas");
      task.status_label = labels[task.status];
      task.structure_role = task.structure_role || (task.type === "PACKAGE" ? (task.parent ? "WORK_PACKAGE" : "DELIVERY") : task.type === "MILESTONE" ? "MILESTONE" : current(task.parent)?.type === "ACTIVITY" ? "SUBTASK" : "TASK");
      task.structure_label = { DELIVERY: "Entrega/Fase", WORK_PACKAGE: "Pacote de trabalho", TASK: "Tarefa", SUBTASK: "Subtarefa", MILESTONE: "Marco" }[task.structure_role];
      task.progress = task.leaf_total ? Math.round(task.leaf_done * 100 / task.leaf_total) : task.status === "DONE" ? 100 : 0;
    }
    const ordered = [];
    const visit = task => { ordered.push(task); tasks.filter(child => child.parent === task.id).forEach(visit); };
    tasks.filter(task => !current(task.parent)).forEach(visit);
    tasks = ordered;
    if (selected && !current(selected)) { selected = null; $("[data-gantt-selection]").replaceChildren(node("span", "Selecione uma tarefa para editar.")); }
    if (selectedLink && !dependencies.some(dep => dep.id === selectedLink)) selectedLink = null;
  }

  function controls() {
    root.dataset.ganttPending = String(history.length > 0);
    $("[data-gantt-undo]").disabled = busy || !history.length;
    $("[data-gantt-redo]").disabled = busy || !future.length;
    $("[data-gantt-review]").disabled = busy || !history.length;
    $("[data-gantt-new]").disabled = busy || !base.can_create;
    $("[data-gantt-discard]").disabled = busy;
    $("[data-gantt-discard]").textContent = history.length ? "Descartar e sair" : "Sair da edição";
    root.setAttribute("aria-busy", String(busy));
  }

  function push(batch) {
    if (busy || !batch.length) return;
    if (operations().length + batch.length > 200) { say("O rascunho atingiu o limite de alterações. Aplique ou desfaça alterações antes de continuar."); return; }
    history.push(batch); future = []; reviewToken = null; previewChanges = [];
    derive(); draw(); controls(); say(`${operations().length} alterações pendentes. Revise para aplicar.`);
  }

  function choose(id, focus = false, toggle = false, preserve = false) {
    if (toggle) { if (selectedIds.has(id)) selectedIds.delete(id); else selectedIds.add(id); }
    else if (!preserve) selectedIds = new Set(id ? [id] : []);
    selected = selectedIds.has(id) ? id : [...selectedIds].at(-1) || null; selectedLink = null;
    id = selected;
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
      selection.replaceChildren(node("span", `${selectedIds.size} selecionada(s) · Ctrl + clique para selecionar`), node("strong", task.title), node("span", `${task.structure_label ? `${task.structure_label} · ` : ""}${task.status_label} · ${task.assignee_name} · ${task.start || "Sem início"} → ${task.end || "Sem término"}`),
        button("Editar tarefa", () => taskPanel(id)), button("Dependências", () => dependencyPanel(id)));
      if (detailURLs.get(id)) selection.append(node("a", "Ver detalhes", { href: detailURLs.get(id) }));
      if (!canDates(task)) selection.append(node("span", isGroup(task) ? "Datas calculadas pelos filhos." : task.capabilities.reason || "Esta tarefa não permite reagendamento."));
    }
    if (!task) $("[data-gantt-selection]").replaceChildren(node("span", "0 selecionadas · Ctrl + clique para selecionar"));
    if (focus) host.focus({ preventScroll: true });
  }

  function draw() {
    const previous = chart ? { left: chart.$container.scrollLeft, top: chart.$container.scrollTop } : null;
    const rows = visibleTasks();
    const shownIds = new Set(rows.map(task => task.id));
    selectedIds = new Set([...selectedIds].filter(id => shownIds.has(id)));
    if (selected && !shownIds.has(selected)) {
      selected = [...selectedIds].at(-1) || null;
      if (!selected) $("[data-gantt-selection]").replaceChildren(node("span", "0 selecionadas · Ctrl + clique para selecionar"));
    }
    const hierarchyControls = $("[data-hierarchy-controls]");
    if (hierarchyControls) hierarchyControls.hidden = !tasks.some(isGroup);
    const heading = node("div", null, { class: "project-gantt-list-heading" });
    heading.append(node("span", "Item do cronograma / responsável"), node("span", "Progresso"));
    list.replaceChildren(heading);
    for (const task of rows) {
      const row = node("div", null, { class: `project-gantt-row project-status-${task.status.toLowerCase()}${isGroup(task) ? " is-group" : ""}`, "data-gantt-row": task.id, "data-structure-role": task.structure_role });
      let depth = 0, parent = current(task.parent);
      while (parent) { depth++; parent = current(parent.parent); }
      row.style.setProperty("--task-depth", depth);
      if (isGroup(task)) {
        const toggle = button(collapsed.has(task.id) ? "+" : "−", () => { if (collapsed.has(task.id)) collapsed.delete(task.id); else collapsed.add(task.id); draw(); });
        toggle.className = "project-hierarchy-toggle";
        toggle.setAttribute("aria-label", `${collapsed.has(task.id) ? "Expandir" : "Recolher"} ${task.title}`);
        toggle.setAttribute("aria-expanded", String(!collapsed.has(task.id)));
        row.append(toggle);
      } else row.append(node("span", "", { class: "project-hierarchy-spacer" }));
      const copy = node("span", null, { class: "project-gantt-row-copy" });
      const title = node("span", null, { class: "project-gantt-row-title" });
      title.append(node("span", "", { class: "project-status-dot" }));
      title.append(node("span", `${task.type === "MILESTONE" ? "◆ " : ""}${task.title}`, { class: "gantt-editor-title", title: task.title }));
      const description = node("small");
      if (["DELIVERY", "WORK_PACKAGE"].includes(task.structure_role)) description.append(node("span", "", {
        class: `project-gantt-kind project-gantt-kind-${task.structure_role.toLowerCase()}`, "aria-hidden": "true", title: task.structure_label,
      }));
      description.append([task.structure_label, task.status_label, task.assignee_name || "Fila de tarefas"].filter(Boolean).join(" · "));
      copy.append(title, description);
      const locate = button(`${task.progress}% →`, () => { choose(task.id, true); chart?.set_scroll_position(task.start); });
      locate.className = "project-gantt-locate"; locate.setAttribute("aria-label", `Localizar ${task.title}`);
      row.append(copy, locate);
      row.addEventListener("click", event => { if (!event.target.closest("button")) choose(task.id, false, event.ctrlKey); });
      row.addEventListener("dblclick", event => { if (!event.ctrlKey && !connection) taskPanel(task.id); });
      list.append(row);
    }
    host.replaceChildren(); chart = null;
    if (!rows.length) {
      host.append(node("p", "Nenhum item programado nesta seleção. Use Nova tarefa ou selecione um item sem programação.", { class: "p-3" }));
      list.style.height = "120px";
      if (selected) choose(selected, false, false, true);
      return;
    }
    const shown = new Set(rows.map(task => task.id));
    chart = new window.Gantt(host, rows.map(task => ({
      id: task.id, name: escape(task.title), start: task.start, end: task.end, progress: task.progress,
      dependencies: dependencies.filter(dep => dep.successor === task.id && shown.has(dep.predecessor)).map(dep => dep.predecessor),
      custom_class: `project-status-${task.status.toLowerCase()}`,
    })), {
      view_mode: scale.value, language: "pt", readonly: true, bar_height: 14, padding: 17,
      upper_header_height: 36, lower_header_height: 30, container_height: Math.min(480, 76 + rows.length * 31 + 18),
      infinite_padding: false, scroll_to: rows.map(task => task.start).sort()[0], auto_move_label: false,
      move_dependencies: false, snap_at: "1d", popup: false, today_button: false,
      is_weekend: day => !working(key(day)), holidays: { "#f1f4f9": "weekend", "#fff0f3": exceptions.filter(day => !day.working).map(day => ({ date: day.date, name: escape(day.label || "Exceção de calendário") })) },
    });
    for (const wrapper of host.querySelectorAll(".bar-wrapper")) {
      const task = current(wrapper.dataset.id), bar = wrapper.querySelector(".bar");
      wrapper.setAttribute("role", "button"); wrapper.setAttribute("tabindex", "0");
      wrapper.setAttribute("aria-label", `${task.title}, ${task.structure_label}, ${task.status_label}, ${task.progress}% concluído, ${task.start} a ${task.end}. Enter para editar.`);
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
        "aria-label": `${port === "S" ? "Início" : "Término"} de ${task.title}`, role: "button",
      }));
    }
    window.GanttGroups.render(host, tasks);
    window.GanttDependencies.render(chart, dependencies, id => current(id)?.title || id);
    list.style.height = `${chart.$container.clientHeight}px`;
    chart.$container.addEventListener("scroll", () => { if (list.scrollTop !== chart.$container.scrollTop) list.scrollTop = chart.$container.scrollTop; }, { passive: true });
    if (previous) { chart.$container.scrollLeft = previous.left; chart.$container.scrollTop = previous.top; list.scrollTop = previous.top; }
    if (selected && current(selected)) { if (!selectedIds.size) selectedIds.add(selected); choose(selected, false, false, true); }
  }

  function closePanel() { if (dialog) { dialog.close(); dialog.remove(); dialog = null; host?.focus({ preventScroll: true }); } }
  function panel(title) {
    closePanel();
    dialog = node("dialog", null, { class: "gantt-editor-dialog", "aria-labelledby": "gantt-panel-title" });
    dialog.append(node("h3", title, { id: "gantt-panel-title" }));
    const content = node("div", null); dialog.append(content);
    dialog.addEventListener("cancel", event => { event.preventDefault(); if (!busy) closePanel(); });
    root.append(dialog); dialog.showModal();
    return content;
  }
  function field(form, label, name, value = "", choices = null) {
    const wrap = node("label", null, { class: "gantt-editor-field" }); wrap.append(node("span", label));
    const input = node(choices ? "select" : "input", null, { name, class: "form-control" });
    if (choices) for (const choice of choices) input.append(node("option", choice.label, { value: choice.id }));
    else input.type = ["start", "end"].includes(name) ? "date" : name === "lag" ? "number" : "text";
    input.value = value ?? ""; wrap.append(input); form.append(wrap); return input;
  }
  function draftActions(task) {
    if (isGroup(task)) return [];
    const allowed = [];
    if (task.capabilities.execute) {
      if (["TODO", "WAITING", "BLOCKED"].includes(task.status)) allowed.push("start");
      if (task.status === "IN_PROGRESS") allowed.push("wait");
      if (["TODO", "IN_PROGRESS", "WAITING"].includes(task.status)) allowed.push("block");
      if (!["DONE", "CANCELLED"].includes(task.status) && !task.source_managed) allowed.push("done");
    }
    if (!task.source_managed) {
      if (["DONE", "CANCELLED"].includes(task.status)) { if (task.capabilities.manage) allowed.push("reopen"); }
      else if (task.capabilities.cancel) allowed.push("cancel");
    }
    return allowed;
  }
  function taskPanel(id = null, initialDay = null) {
    if (busy) return;
    const task = id ? current(id) : null;
    if (!task && !base.can_create) { say("Você não tem permissão para criar tarefas neste projeto."); return; }
    if (task) { selected = id; if (!selectedIds.has(id)) selectedIds = new Set([id]); }
    const content = panel(task ? "Editar tarefa" : "Nova tarefa");
    const form = node("form", null); content.append(form);
    if (!task) {
      const unplanned = tasks.filter(item => !item.start || !item.end);
      if (unplanned.length) {
        const picker = field(form, "Ou programar tarefa existente", "existing", "", [{ id: "", label: "Criar nova" }, ...unplanned.map(item => ({ id: item.id, label: item.title }))]);
        picker.addEventListener("change", () => { if (picker.value) taskPanel(picker.value); });
      }
    }
    const title = field(form, "Título", "title", task?.title || ""); title.required = true; title.maxLength = 240;
    const start = field(form, "Início", "start", task?.start || initialDay || defaultDay()); start.required = true;
    const end = field(form, "Término", "end", task?.end || initialDay || start.value); end.required = true;
    for (const input of [start, end]) { input.min = base.start; input.max = base.end; }
    const assignee = field(form, "Responsável", "assignee", task?.assignee ?? base.actor, [{ id: "", label: "Fila de tarefas" }, ...base.users]);
    const reason = field(form, "Justificativa (quando exigida)", "justification"); reason.maxLength = 4000;
    let type, parent, role, capability, criteria, action;
    if (!task) {
      type = field(form, "Tipo", "structure_type", "ACTIVITY", [{ id: "ACTIVITY", label: "Tarefa" }, { id: "MILESTONE", label: "Marco" }]);
      const parents = base.tasks.filter(item => item.type !== "MILESTONE" && !item.source_managed && !["DONE", "CANCELLED"].includes(item.status));
      const deliveries = parents.filter(item => item.structure_role === "DELIVERY");
      parent = field(form, "Agrupador", "parent", deliveries.length === 1 ? deliveries[0].id : "", [{ id: "", label: "Selecione" }, ...parents.map(item => ({ id: item.id, label: item.title }))]);
      parent.required = true;
      form.append(node("p", "Para passos simples de uma tarefa, prefira o checklist. Subtarefas continuam disponíveis.", { class: "small text-muted" }));
      type.addEventListener("change", () => {
        for (const option of parent.options) {
          const candidate = current(option.value);
          option.disabled = !!candidate && type.value === "MILESTONE" && candidate.type !== "PACKAGE";
        }
        if (parent.selectedOptions[0]?.disabled) parent.value = "";
      });
      role = field(form, "Papel requerido (fila de tarefas)", "required_role", "", [{ id: "", label: "Nenhum" }, ...base.roles]);
      capability = field(form, "Permissão requerida (fila de tarefas)", "required_capability", "", [{ id: "", label: "Nenhuma" }, ...base.capabilities]);
      criteria = field(form, "Critérios de aceite", "acceptance_criteria");
      type.addEventListener("change", () => { end.disabled = type.value === "MILESTONE"; if (end.disabled) end.value = start.value; });
      start.addEventListener("change", () => { if (type.value === "MILESTONE") end.value = start.value; });
    } else {
      title.disabled = !canEdit(task);
      assignee.disabled = task.source_managed || ["DONE", "CANCELLED"].includes(task.status) || !task.capabilities.assign;
      start.disabled = end.disabled = !canDates(task);
      if (task.type === "MILESTONE") { end.disabled = true; start.addEventListener("change", () => { end.value = start.value; }); }
      action = field(form, "Alterar situação", "action", "", [{ id: "", label: "Manter situação" }, ...draftActions(task).map(value => ({ id: value, label: actions[value] }))]);
      content.append(button("Dependências", () => dependencyPanel(id)));
      if (!canDates(task)) form.append(node("p", task.capabilities.reason || "Datas indisponíveis para esta tarefa."));
    }
    const error = node("p", "", { role: "alert", class: "project-text-overdue" }); form.append(error);
    form.append(node("button", "Adicionar ao rascunho", { type: "submit", class: "btn btn-primary" }), button("Fechar", closePanel));
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (busy) return;
      const batch = [];
      if (!task || canDates(task)) {
        if (start.value > end.value || !working(start.value) || !working(end.value)) { error.textContent = "Informe datas ordenadas em dias úteis."; return; }
      }
      if (!task) {
        if (!assignee.value && !role.value && !capability.value) { error.textContent = "Informe um responsável ou uma função requerida."; return; }
        if (role.value && capability.value) { error.textContent = "Selecione um papel ou uma permissão, nunca ambos."; return; }
        selected = `new:${++nextRef}`; selectedIds = new Set([selected]);
        batch.push({ type: "create", ref: selected, title: title.value, start: start.value, end: end.value,
          structure_type: type.value, parent: parent.value || null, assignee: assignee.value ? Number(assignee.value) : null,
          required_role: role.value || null, required_capability: capability.value || null, acceptance_criteria: criteria.value });
      } else {
        if (!title.disabled && title.value !== task.title) batch.push({ type: "update", ref: id, title: title.value });
        if (!start.disabled && (start.value !== task.start || end.value !== task.end)) batch.push({ type: "dates", ref: id, start: start.value, end: end.value });
        if (!assignee.disabled && String(assignee.value) !== String(task.assignee ?? "")) batch.push({ type: "assign", ref: id, assignee: assignee.value ? Number(assignee.value) : null, justification: reason.value });
        if (action.value) batch.push({ type: "transition", ref: id, action: action.value, justification: reason.value });
        if (batch.some(op => (op.type === "assign" && op.assignee === null) || (op.type === "transition" && ["wait", "block", "cancel", "reopen"].includes(op.action))) && !reason.value.trim()) { error.textContent = "Informe a justificativa da ação."; return; }
      }
      closePanel(); push(batch);
    });
  }

  function dependencyPanel(id, depId = null, successorId = null, remove = false) {
    if (busy) return;
    const dep = dependencies.find(item => item.id === depId);
    const content = panel(dep ? "Editar dependência" : "Dependências");
    const form = node("form", null); content.append(form);
    const choices = tasks.filter(task => !isGroup(task) && task.start && task.end).map(task => ({ id: task.id, label: task.title }));
    const external = dep && !current(dep.predecessor);
    const predecessorChoices = external ? [{ id: dep.predecessor, label: dep.predecessor_title || base.dependencies.find(item => item.id === dep.id)?.predecessor_title || "Predecessora externa" }, ...choices] : choices;
    const predecessor = field(form, "Predecessora", "predecessor", dep?.predecessor || id, predecessorChoices);
    const successor = field(form, "Sucessora", "successor", dep?.successor || successorId || "", [{ id: "", label: "Selecione" }, ...choices.filter(choice => !current(choice.id).source_managed)]);
    if (external) { predecessor.disabled = true; successor.disabled = true; }
    const dependencyType = field(form, "Tipo de dependência", "dependency_type", dep?.dependency_type || "FS", [{ id: "FS", label: "FS · Término → início" }, { id: "SS", label: "SS · Início → início" }, { id: "FF", label: "FF · Término → término" }, { id: "SF", label: "SF · Início → término" }]);
    const lag = field(form, "Intervalo em dias úteis", "lag", dep?.lag || 0); lag.min = 0; lag.max = 3650; lag.required = true;
    const reason = field(form, "Justificativa da alteração / remoção", "justification"); reason.required = !!dep;
    const error = node("p", "", { role: "alert", class: "project-text-overdue" }); form.append(error);
    const commit = deleting => {
      if (busy) return;
      if (dep && !reason.value.trim()) { error.textContent = "Informe a justificativa."; return; }
      if (!deleting && (!successor.value || predecessor.value === successor.value)) { error.textContent = "Selecione duas tarefas diferentes."; return; }
      const op = deleting ? { type: "remove_dependency", ref: dep.id, justification: reason.value } : {
        type: "dependency", ref: dep?.id || `link:${++nextRef}`, predecessor: predecessor.value, successor: successor.value, dependency_type: dependencyType.value, lag: Number(lag.value), justification: reason.value,
      };
      closePanel(); selectedLink = null; linking = null; push([op]);
    };
    form.append(node("button", remove ? "Manter e editar ligação" : "Adicionar ao rascunho", { type: "submit", class: "btn btn-primary" }));
    form.addEventListener("submit", event => { event.preventDefault(); commit(false); });
    if (dep) form.append(button("Remover ligação do rascunho", () => commit(true)));
    form.append(button("Fechar", closePanel));
    if (!dep) {
      content.append(node("h4", "Ligações existentes"));
      for (const item of dependencies.filter(item => item.predecessor === id || item.successor === id)) {
        content.append(button(`${current(item.predecessor)?.title || item.predecessor_title} → ${current(item.successor)?.title || item.successor_title} (${item.dependency_type || "FS"} · ${item.lag} dias úteis)`, () => dependencyPanel(id, item.id)));
      }
    }
  }

  async function request(url, data) {
    const response = await fetch(url, { method: data ? "POST" : "GET", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": toolbar.querySelector('[name="csrfmiddlewaretoken"]').value },
      ...(data ? { body: JSON.stringify(data) } : {}),
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const texts = value => value && typeof value === "object" ? Object.values(value).flatMap(texts) : [String(value)];
      const error = new Error(payload ? texts(payload).join(" · ") : "Não foi possível concluir a requisição. Tente novamente.");
      error.status = response.status; throw error;
    }
    if (!payload || typeof payload !== "object") throw new Error("Resposta inválida do servidor. Verifique sua sessão antes de tentar novamente.");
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
  async function review() {
    if (busy || !history.length) return;
    busy = true; controls(); say("Revisando alterações e dependências…");
    try {
      const result = await request(toolbar.dataset.simulateUrl, { version: base.version, operations: operations() });
      reviewToken = result.token;
      previewChanges = result.changes; derive(); draw();
      const content = panel("Revisar alterações do Gantt");
      if (result.conflicts.length) {
        for (const conflict of result.conflicts) content.append(node("p", conflict, { role: "alert", class: "project-text-overdue" }));
      } else {
        content.append(node("p", `${result.changes.length} itens afetados. Inclui alterações indiretas e itens fora dos filtros atuais.`));
        const table = node("table", null, { class: "table" });
        const head = node("tr", null); for (const title of ["Item", "Antes", "Depois"]) head.append(node("th", title));
        const thead = node("thead", null); thead.append(head); table.append(thead);
        const body = node("tbody", null);
        const describe = (value, kind) => {
          if (!value) return "Não existe";
          if (kind === "dependency") return `${current(value.predecessor)?.title || base.tasks.find(task => task.id === value.predecessor)?.title || value.predecessor} → ${current(value.successor)?.title || value.successor} · ${value.dependency_type || "FS"} · ${value.lag} dias úteis`;
          const type = value.structure_label;
          const parent = value.parent ? current(value.parent)?.title || base.tasks.find(task => task.id === value.parent)?.title : null;
          const requirement = base.roles.find(item => item.id === value.required_role)?.label || base.capabilities.find(item => item.id === value.required_capability)?.label;
          return [value.title, type, parent && `Agrupador: ${parent}`, `${value.start || "Sem início"} → ${value.end || "Sem término"}`, labels[value.status], value.assignee_name || "Fila de tarefas", requirement, value.acceptance_criteria && `Aceite: ${value.acceptance_criteria}`].filter(Boolean).join(" · ");
        };
        for (const change of result.changes) {
          const row = node("tr", null);
          row.append(node("td", `${change.kind === "dependency" ? "Dependência" : change.title}${change.indirect ? " (impacto indireto)" : ""}`), node("td", describe(change.before, change.kind)), node("td", describe(change.after, change.kind)));
          body.append(row);
        }
        table.append(body); content.append(table);
        const apply = button("Aplicar todas as alterações", async () => {
          if (busy || !reviewToken) return;
          busy = true; controls(); apply.disabled = true; back.disabled = true; say("Aplicando alterações…");
          try { const result = await request(toolbar.dataset.applyUrl, { token: reviewToken }); selected = result.ids?.[selected] || selected; selectedIds = new Set([...selectedIds].map(id => result.ids?.[id] || id)); reloadSaved(); }
          catch (error) {
            reviewToken = null;
            content.append(node("p", error.message, { role: "alert", class: "project-text-overdue" }));
            say("Não foi possível confirmar a aplicação. O rascunho foi preservado; revise novamente.");
          } finally { busy = false; controls(); back.disabled = false; }
        });
        content.append(apply);
      }
      const back = button("Voltar ao rascunho", closePanel); content.append(back);
      say(result.conflicts.length ? "Corrija os conflitos para aplicar." : "Revisão pronta. Confira os impactos antes de aplicar.");
    } catch (error) {
      say(error.message);
      const content = panel("Não foi possível revisar");
      content.append(node("p", error.message, { role: "alert" }));
      if (error.status === 409) content.append(button("Atualizar base e revisar novamente", async () => {
        if (busy) return;
        busy = true; controls();
        try {
          const fresh = await request(toolbar.dataset.dataUrl);
          if (!fresh.can_edit) throw new Error(fresh.reason);
          const previous = clone(base);
          Object.assign(base, fresh); reviewToken = null; previewChanges = [];
          try { derive(); } catch (error) { Object.assign(base, previous); derive(); throw error; }
          draw(); closePanel();
          say("Base atualizada. Revise novamente para comparar seu rascunho com os dados atuais.");
        } catch (failure) { say(failure.message); }
        finally { busy = false; controls(); }
      }));
      content.append(button("Voltar ao rascunho", closePanel));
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
    if (start < base.start || end > base.end || start > end) { say("O período deve caber no projeto e o término não pode anteceder o início."); return; }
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
    say(`Clique nos destinos; solte Ctrl para adicionar; Escape cancela · ${edges.length} relações · ${ignored} ignoradas (autorrelações ou duplicatas).`);
  }
  function beginConnection(origins, port) {
    const groups = origins.map(current).filter(isGroup);
    if (groups.length) { say(`Desmarque os agrupadores: ${groups.map(task => task.title).join(", ")}.`); return false; }
    if (origins.some(id => current(id)?.capabilities.dependencies === false || !current(id).start || !current(id).end)) { say("Uma das origens não permite ligações ou não possui datas completas."); return false; }
    connection = { origins: [...origins], port, destinations: [] };
    root.classList.add("gantt-is-connecting"); connectionFeedback(); return true;
  }
  function toggleDestination(id, port) {
    const index = connection.destinations.findIndex(item => item.id === id && item.port === port);
    if (index >= 0) { connection.destinations.splice(index, 1); connectionFeedback(); return true; }
    const task = current(id);
    if (!task || isGroup(task) || task.source_managed || task.capabilities.dependencies === false || !task.start || !task.end) { say("Destino recusado: selecione uma tarefa do projeto com permissão, datas completas e sem origem externa."); return false; }
    const candidates = [...connection.destinations, { id, port }];
    const { edges } = connectionEdges(candidates);
    const graph = new Map();
    for (const dep of [...(base.dependency_graph || []), ...dependencies, ...edges]) { if (!graph.has(dep.predecessor)) graph.set(dep.predecessor, []); graph.get(dep.predecessor).push(dep.successor); }
    const visiting = new Set(), visited = new Set();
    const cyclic = id => { if (visiting.has(id)) return true; if (visited.has(id)) return false; visiting.add(id); if ((graph.get(id) || []).some(cyclic)) return true; visiting.delete(id); visited.add(id); return false; };
    if ([...graph.keys()].some(cyclic)) { say(`Destino recusado: ${task.title} provocaria um ciclo. Os destinos anteriores foram mantidos.`); return false; }
    if (operations().length + edges.length > 200) { say("Destino recusado: o conjunto excede o limite de 200 alterações do rascunho."); return false; }
    connection.destinations = candidates; connectionFeedback(); return true;
  }
  function endConnection(commit = false) {
    if (!connection) return;
    const { edges, ignored } = connectionEdges(connection.destinations);
    connection = null; root.classList.remove("gantt-is-connecting");
    host.querySelector(".gantt-provisional-links")?.remove();
    host.querySelectorAll(".is-link-destination").forEach(item => item.classList.remove("is-link-destination"));
    if (commit && edges.length) push(edges.map(edge => ({ type: "dependency", ref: `link:${++nextRef}`, ...edge })));
    say(commit ? `${edges.length} relações adicionadas ao rascunho; ${ignored} ignoradas. Ctrl + clique para selecionar.` : "Ligações canceladas. Seleção preservada.");
  }
  function cancelPointer() {
    endConnection(false);
    if (!pointer) return;
    pointer = null; linking = null; host.querySelector(".gantt-drag-preview")?.remove(); say("Interação cancelada.");
  }
  function bindPointer() {
    host.addEventListener("pointerdown", event => {
      if (busy || event.button !== 0) return;
      const wrapper = event.target.closest(".bar-wrapper");
      if (!wrapper) return;
      const task = current(wrapper.dataset.id);
      const gesture = event.target.dataset.gesture;
      if (event.ctrlKey) {
        event.preventDefault(); event.stopPropagation(); host.focus({ preventScroll: true });
        if (gesture === "link") {
          if (connection) toggleDestination(task.id, event.target.dataset.port);
          else if (selectedIds.has(task.id)) beginConnection([...selectedIds], event.target.dataset.port);
          else say("Selecione a barra com Ctrl + clique antes de escolher o nó de origem.");
        } else if (!connection) choose(task.id, false, true);
        return;
      }
      if (connection) { event.preventDefault(); return; }
      choose(task.id);
      if (!gesture || (gesture !== "link" && !canDates(task))) return;
      if (gesture === "link" && task.capabilities.dependencies === false) { event.preventDefault(); say("Esta tarefa não permite editar dependências."); return; }
      event.preventDefault(); event.stopPropagation(); host.focus({ preventScroll: true });
      pointer = { id: task.id, gesture, port: event.target.dataset.port, clientX: event.clientX, clientY: event.clientY, start: task.start, end: task.end, next: null };
      if (gesture === "link") { linking = task.id; say("Arraste até o nó de início ou término da sucessora. Escape cancela."); }
    }, true);
    window.addEventListener("pointermove", event => {
      if (!pointer || busy || pointer.gesture === "link") return;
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
        } else say("Ligação cancelada. Solte sobre um nó da sucessora.");
      } else if (finished.next) proposeDates(current(finished.id), finished.next.start, finished.next.end);
    });
    window.addEventListener("keyup", event => { if (event.key === "Control" && connection) endConnection(true); });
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
        say("Ligação selecionada. Enter para editar; Delete para remover com justificativa.");
        hit.focus();
      }
    });
    host.addEventListener("dblclick", event => {
      if (busy || event.ctrlKey || connection || event.target.closest("[data-port]")) { event.preventDefault(); return; }
      const hit = event.target.closest("[data-dependency]");
      if (hit) { dependencyPanel(null, hit.dataset.dependency); return; }
      const wrapper = event.target.closest(".bar-wrapper");
      if (wrapper) taskPanel(wrapper.dataset.id);
      else if (chart && event.target.closest("svg")) taskPanel(null, snap(dayAtX(event.clientX - chart.$svg.getBoundingClientRect().left)));
    });
  }

  function shortcuts(event) {
    if (!active || busy || event.target.closest("input, select, textarea, [contenteditable='true']")) return;
    if (dialog?.open) { if (event.key === "Escape") { event.preventDefault(); closePanel(); } return; }
    const command = event.ctrlKey || event.metaKey;
    if (command && event.key.toLowerCase() === "z") { event.preventDefault(); undo(event.shiftKey); return; }
    if (command && event.key === "Enter") { event.preventDefault(); review(); return; }
    if (event.key === "Escape") { event.preventDefault(); cancelPointer(); linking = null; say("Interação cancelada."); return; }
    if (event.altKey && ["ArrowLeft", "ArrowRight"].includes(event.key) && selected) {
      event.preventDefault(); const task = current(selected); if (!canDates(task)) { say(task.capabilities.reason || "Esta tarefa não permite reagendamento."); return; }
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
    } else if (event.key === "Delete" && selectedLink) { event.preventDefault(); dependencyPanel(null, selectedLink, null, true); }
    else if (event.key.toLowerCase() === "n") { event.preventDefault(); taskPanel(); }
    else if (event.key.toLowerCase() === "l" && selected && !isGroup(current(selected))) { event.preventDefault(); linking = selected; say("Selecione a sucessora com ↑ / ↓ e pressione Enter. Escape cancela."); }
  }
  function undo(redo = false) {
    if (busy) return;
    const from = redo ? future : history, to = redo ? history : future;
    if (!from.length) return;
    to.push(from.pop()); reviewToken = null; previewChanges = []; derive(); draw(); controls();
    say(`${operations().length} alterações pendentes.`);
  }
  function startEditing() {
    if (active || !base.can_edit) return;
    active = true;
    collapsed = new Set([...root.querySelectorAll("[data-hierarchy-toggle][aria-expanded='false']")].map(element => element.dataset.hierarchyToggle));
    root.classList.add("gantt-is-editing"); root.setAttribute("tabindex", "-1");
    $("[data-gantt-edit]").hidden = true; $("[data-gantt-edit-actions]").hidden = false;
    const replaceControl = selector => { const previous = $(selector), replacement = previous.cloneNode(true); if (previous instanceof HTMLSelectElement) replacement.value = previous.value; previous.replaceWith(replacement); replacement.disabled = false; return replacement; };
    scale = replaceControl("[data-gantt-scale]"); startButton = replaceControl("[data-gantt-start]"); todayButton = replaceControl("[data-gantt-today]");
    const oldContainer = $(".gantt-container");
    const oldScroll = oldContainer ? { left: oldContainer.scrollLeft, top: oldContainer.scrollTop } : null;
    const layout = $(".project-gantt-layout");
    list = node("div", null, { class: "project-gantt-list", "data-gantt-list": "", tabindex: "0", role: "region", "aria-label": "Itens do cronograma" });
    host = node("div", null, { id: "project-gantt", tabindex: "0", role: "region", "aria-label": "Editor gráfico do cronograma" });
    layout.replaceChildren(list, host);
    $(".project-timeline-empty")?.remove();
    for (const previous of root.querySelectorAll("[data-hierarchy-all]")) {
      const replacement = previous.cloneNode(true); previous.replaceWith(replacement);
      replacement.addEventListener("click", () => { collapsed = replacement.dataset.hierarchyAll === "collapse" ? new Set(tasks.filter(isGroup).map(task => task.id)) : new Set(); draw(); });
    }
    derive(); draw();
    if (oldScroll && chart) { chart.$container.scrollLeft = oldScroll.left; chart.$container.scrollTop = oldScroll.top; }
    scale.addEventListener("change", () => { endConnection(false); draw(); });
    startButton.addEventListener("click", () => chart?.set_scroll_position(visibleTasks().map(task => task.start).sort()[0]));
    todayButton.addEventListener("click", () => chart?.scroll_current());
    list.addEventListener("scroll", () => { if (chart && chart.$container.scrollTop !== list.scrollTop) chart.$container.scrollTop = list.scrollTop; }, { passive: true });
    bindPointer(); controls(); host.focus(); say("Edição ativa · Ctrl + clique: seleção múltipla.");
  }
  $("[data-gantt-edit]").addEventListener("click", startEditing);
  $("[data-gantt-new]").addEventListener("click", () => taskPanel());
  $("[data-gantt-undo]").addEventListener("click", () => undo());
  $("[data-gantt-redo]").addEventListener("click", () => undo(true));
  $("[data-gantt-review]").addEventListener("click", review);
  $("[data-gantt-discard]").addEventListener("click", () => {
    if (busy) return;
    if (!history.length) { reloadSaved(); return; }
    const content = panel("Descartar alterações pendentes?");
    content.append(node("p", "As alterações deste rascunho serão perdidas e o Gantt voltará ao modo de visualização."), button("Descartar e sair", reloadSaved), button("Continuar editando", closePanel));
  });
  $("[data-gantt-help]").addEventListener("click", () => {
    const content = panel("Atalhos do Gantt");
    content.append(node("p", "Ctrl + clique: multiseleção · Ctrl + nó: ligar seleção; clique nos destinos e solte Ctrl · ↑ / ↓: selecionar tarefa · Alt + ← / →: mover um dia útil · Alt + Shift + ← / →: ajustar término · Enter: editar seleção · N: nova tarefa · L: ligar à sucessora · Delete: remover ligação · Ctrl/Cmd + Z: desfazer · Ctrl/Cmd + Shift + Z: refazer · Ctrl/Cmd + Enter: revisar · Escape: cancelar interação."), button("Fechar", closePanel));
  });
  root.addEventListener("keydown", shortcuts);
  window.addEventListener("beforeunload", event => { if (history.length) { event.preventDefault(); event.returnValue = ""; } });
  document.querySelector("[data-project-filters] a.btn-primary")?.addEventListener("click", event => { if (active) { event.preventDefault(); taskPanel(); } });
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
      if (selectedIds.size) $("[data-gantt-selection]").prepend(node("span", `${selectedIds.size} selecionada(s)`));
      const container = $(".gantt-container"); if (container) { container.scrollLeft = saved.left; container.scrollTop = saved.top; }
    }
  } catch { /* View restoration is optional; editing does not depend on browser storage. */ }
})();
