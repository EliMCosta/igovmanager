(() => {
  "use strict";
  document.querySelectorAll("[data-project-viewport]").forEach(viewport => {
    const updateHeight = () => {
      if (document.fullscreenElement === viewport) return;
      const top = viewport.getBoundingClientRect().top + window.scrollY;
      viewport.style.setProperty("--project-viewport-top", `${Math.ceil(top)}px`);
    };
    updateHeight();
    const observer = new ResizeObserver(() => requestAnimationFrame(updateHeight));
    observer.observe(viewport.parentElement);
    window.addEventListener("resize", updateHeight);
    const expand = viewport.querySelector("[data-project-expand]");
    if (!expand || !document.fullscreenEnabled) return;
    const originalLabel = expand.getAttribute("aria-label");
    expand.hidden = false;
    expand.addEventListener("click", async () => {
      const message = viewport.querySelector("[data-project-expand-message]");
      message.textContent = "";
      try {
        if (document.fullscreenElement === viewport) await document.exitFullscreen();
        else await viewport.requestFullscreen();
      } catch {
        message.textContent = "Não foi possível alterar a tela cheia. Tente novamente.";
      }
    });
    document.addEventListener("fullscreenchange", () => {
      const expanded = document.fullscreenElement === viewport;
      const label = expanded ? "Restaurar visualização" : originalLabel;
      expand.querySelector("[data-action-label]").textContent = label;
      expand.setAttribute("aria-label", label);
      expand.title = label;
      expand.setAttribute("aria-pressed", String(expanded));
      updateHeight();
      if (!expanded) expand.focus({ preventScroll: true });
    });
  });
  const hierarchyRows = [...document.querySelectorAll("[data-hierarchy-row]")];
  const collapsed = new Set();
  const ancestors = new Map(hierarchyRows.map(row => [row.dataset.hierarchyRow, row.dataset.ancestors.split(" ").filter(Boolean)]));
  const toggles = [...document.querySelectorAll("[data-hierarchy-toggle]")].filter(button => {
    const hasChildren = hierarchyRows.some(row => ancestors.get(row.dataset.hierarchyRow).includes(button.dataset.hierarchyToggle));
    button.hidden = !hasChildren;
    return hasChildren;
  });
  const updateHierarchy = () => {
    hierarchyRows.forEach(row => { row.hidden = ancestors.get(row.dataset.hierarchyRow).some(id => collapsed.has(id)); });
    toggles.forEach(button => {
      const expanded = !collapsed.has(button.dataset.hierarchyToggle);
      button.setAttribute("aria-expanded", String(expanded));
      button.setAttribute("aria-label", `${expanded ? "Recolher" : "Expandir"} ${button.dataset.title}`);
      button.firstElementChild.textContent = expanded ? "−" : "+";
    });
    document.dispatchEvent(new CustomEvent("project-hierarchy-change"));
  };
  toggles.forEach(button => button.addEventListener("click", () => {
    const id = button.dataset.hierarchyToggle;
    if (collapsed.has(id)) collapsed.delete(id); else collapsed.add(id);
    updateHierarchy();
  }));
  document.querySelectorAll("[data-hierarchy-controls]").forEach(controls => { controls.hidden = !toggles.length; });
  document.querySelectorAll("[data-hierarchy-all]").forEach(button => button.addEventListener("click", () => {
    collapsed.clear();
    if (button.dataset.hierarchyAll === "collapse") toggles.forEach(toggle => collapsed.add(toggle.dataset.hierarchyToggle));
    updateHierarchy();
  }));
  const chartData = document.getElementById("project-gantt-data");
  if (chartData && window.Gantt) {
    const rawTasks = JSON.parse(chartData.textContent);
    const byId = new Map(rawTasks.map(task => [task.id, task]));
    const escapeLabel = value => { const span = document.createElement("span"); span.textContent = value; return span.innerHTML; };
    // Frappe inserts labels as SVG markup. Keep the original text for accessible details.
    const tasks = rawTasks.map(task => ({ ...task, name: escapeLabel(task.name) }));
    const exceptions = JSON.parse(document.getElementById("project-calendar-data").textContent);
    if (tasks.length) {
      const host = document.getElementById("project-gantt");
      const list = document.querySelector("[data-gantt-list]");
      const selection = document.querySelector("[data-gantt-selection]");
      const dateFormat = new Intl.DateTimeFormat("pt-BR", { day: "2-digit", month: "short", year: "numeric" });
      const formatDate = value => dateFormat.format(new Date(`${value}T12:00:00`));
      const dateKey = day => `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(day.getDate()).padStart(2, "0")}`;
      const workingExceptions = new Map(exceptions.map(item => [item.date, item.working]));
      let selectedId = null;
      const selectTask = id => {
        const task = byId.get(id);
        selectedId = id;
        host.querySelectorAll(".bar-wrapper").forEach(bar => {
          bar.classList.toggle("is-selected", bar.dataset.id === id);
          bar.setAttribute("aria-pressed", String(bar.dataset.id === id));
        });
        list.querySelectorAll("[data-gantt-row]").forEach(row => row.classList.toggle("is-selected", row.dataset.ganttRow === id));
        const link = document.createElement(task.url ? "a" : "span");
        if (task.url) link.href = task.url;
        link.textContent = task.name;
        const status = document.createElement("span");
        status.className = `project-selection-status ${task.custom_class}`;
        status.textContent = task.status_label;
        const dates = document.createElement("span");
        dates.textContent = `${formatDate(task.start)} → ${formatDate(task.end)}`;
        const owner = document.createElement("span");
        owner.textContent = `${task.assignee_name} · Prioridade ${task.priority_label.toLowerCase()} · ${task.progress}% concluído`;
        selection.replaceChildren(link, status, dates, owner);
        if (task.overdue || task.blocked_by_dependency) {
          const warning = document.createElement("span");
          warning.className = "project-text-overdue";
          warning.textContent = [task.overdue && "Atrasada", task.blocked_start && "Dependência pendente de início", task.blocked_finish && "Dependência pendente de conclusão"].filter(Boolean).join(" · ");
          selection.append(warning);
        }
      };
      const chart = new window.Gantt(host, tasks, {
        view_mode: "Week", language: "pt", readonly: true,
        bar_height: 20, padding: 7, upper_header_height: 36, lower_header_height: 30,
        container_height: Math.min(480, 76 + tasks.length * 27 + 18),
        infinite_padding: false, scroll_to: tasks.reduce((start, task) => task.start < start ? task.start : start, tasks[0].start),
        today_button: false, auto_move_label: false,
        is_weekend: day => workingExceptions.has(dateKey(day)) ? !workingExceptions.get(dateKey(day)) : [0, 6].includes(day.getDay()),
        readonly_dates: true, readonly_progress: true, move_dependencies: false,
        holidays: { "#f1f4f9": "weekend", "#fff0f3": exceptions.filter(item => !item.working).map(item => ({ date: item.date, name: escapeLabel(item.label) })) },
        popup: false,
      });
      const decorateBars = () => {
        const editorData = document.getElementById("project-gantt-editor-data");
        host.querySelectorAll(".bar-wrapper").forEach(wrapper => {
          const task = byId.get(wrapper.dataset.id);
          wrapper.classList.toggle("project-group", task.group);
          wrapper.classList.toggle("project-overdue", task.overdue);
          wrapper.classList.toggle("project-milestone", task.type === "MILESTONE");
          wrapper.setAttribute("tabindex", "0");
          wrapper.setAttribute("role", "button");
          wrapper.setAttribute("aria-pressed", "false");
          wrapper.setAttribute("aria-label", `${task.name}, ${task.status_label}, ${formatDate(task.start)} a ${formatDate(task.end)}. Ver detalhes`);
          if (task.type === "MILESTONE") {
            const bar = wrapper.querySelector(".bar");
            if (!bar.dataset.milestone) {
              const x = Number(bar.getAttribute("x")) + 8;
              const y = Number(bar.getAttribute("y")) + Number(bar.getAttribute("height")) / 2;
              bar.setAttribute("x", x - 7); bar.setAttribute("y", y - 7);
              bar.setAttribute("width", 14); bar.setAttribute("height", 14);
              bar.setAttribute("rx", 2); bar.setAttribute("ry", 2);
              bar.setAttribute("transform", `rotate(45 ${x} ${y})`);
              bar.dataset.milestone = "true";
              const label = wrapper.querySelector(".bar-label");
              label.classList.add("big");
              label.setAttribute("x", x + 18);
            }
          }
        });
        if (editorData) window.GanttDependencies.render(chart, JSON.parse(editorData.textContent).dependencies, id => rawTasks.find(task => task.id === id)?.name || id);
        list.style.height = `${chart.$container.clientHeight}px`;
        if (selectedId) selectTask(selectedId);
      };
      decorateBars();
      document.addEventListener("project-hierarchy-change", () => {
        const visibleIds = new Set(hierarchyRows.filter(row => !row.hidden).map(row => row.dataset.hierarchyRow));
        const visibleTasks = tasks.filter(task => visibleIds.has(task.id)).map(task => ({
          ...task, dependencies: task.dependencies.filter(id => visibleIds.has(id)),
        }));
        if (selectedId && !visibleIds.has(selectedId)) {
          selectedId = ancestors.get(selectedId).find(id => visibleIds.has(id)) || null;
        }
        const left = chart.$container.scrollLeft;
        chart.options.container_height = Math.min(480, 76 + visibleTasks.length * 27 + 18);
        chart.refresh(visibleTasks);
        chart.$container.scrollLeft = left;
        list.scrollTop = chart.$container.scrollTop;
        decorateBars();
      });
      host.addEventListener("click", event => {
        const bar = event.target.closest(".bar-wrapper");
        if (bar) selectTask(bar.dataset.id);
      });
      host.addEventListener("keydown", event => {
        const bar = event.target.closest(".bar-wrapper");
        if (bar && ["Enter", " "].includes(event.key)) {
          event.preventDefault();
          selectTask(bar.dataset.id);
        }
      });
      // Both panes use the same header and row heights, including after zooming.
      list.addEventListener("scroll", () => { chart.$container.scrollTop = list.scrollTop; }, { passive: true });
      chart.$container.addEventListener("scroll", () => { list.scrollTop = chart.$container.scrollTop; }, { passive: true });
      list.addEventListener("click", event => {
        const button = event.target.closest("[data-gantt-locate]");
        if (!button) return;
        const id = button.dataset.ganttLocate;
        chart.set_scroll_position(byId.get(id).start);
        selectTask(id);
      });
      document.querySelector("[data-gantt-scale]").addEventListener("change", event => {
        chart.change_view_mode(event.target.value);
        decorateBars();
        if (selectedId) chart.set_scroll_position(byId.get(selectedId).start);
      });
      document.querySelector("[data-gantt-today]").addEventListener("click", () => chart.scroll_current());
      document.querySelector("[data-gantt-start]").addEventListener("click", () => chart.set_scroll_position(chart.options.scroll_to));
    }
  }
  const filters = document.querySelector("[data-project-filters]");
  if (filters) {
    document.querySelectorAll('nav[aria-label="Visões do projeto"] a').forEach(link => {
      if (/\/(trabalho|kanban|gantt)\/$/.test(link.pathname)) link.search = window.location.search;
    });
  }
  const board = document.querySelector("[data-project-board]");
  if (!board) return;
  document.querySelector("[data-board-compact]").addEventListener("change", event => board.classList.toggle("is-compact", event.target.checked));
  const announcement = document.querySelector("[data-board-announcement]");
  let dragged = null;
  let pendingForm = null;
  const reasonDialog = document.querySelector("[data-move-dialog]");
  const reasonLabels = {
    wait: "Motivo da espera",
    block: "Motivo do bloqueio",
    cancel: "Motivo do cancelamento",
    reopen: "Motivo da reabertura",
  };
  const updateAction = form => {
    const action = form.elements.action.value;
    const reasonLabel = reasonLabels[action];
    const reason = form.querySelector("[data-action-reason]");
    reason.hidden = !reasonLabel;
    reason.querySelector("label").textContent = reasonLabel ? `${reasonLabel} (obrigatório)` : "Justificativa";
    form.elements.justification.required = Boolean(reasonLabel);
    form.elements.justification.placeholder = reasonLabel ? "Explique o motivo" : "";
    form.elements.justification.disabled = !reasonLabel;
    const button = form.querySelector("[data-action-submit]");
    button.textContent = action ? form.elements.action.selectedOptions[0].textContent : "Mover para o fim";
    button.classList.toggle("btn-outline-danger", action === "cancel");
    button.classList.toggle("btn-outline-primary", action !== "cancel");
    form.querySelector("[data-action-help]").textContent = action === "cancel"
      ? "A atividade será marcada como cancelada. O cartão continuará no histórico do projeto."
      : action ? "Altera a situação da atividade e move o cartão para a coluna correspondente."
        : "Move o cartão para o final da coluna atual, sem alterar a situação.";
  };
  board.querySelectorAll(".project-card-form").forEach(form => {
    updateAction(form);
    form.elements.action.addEventListener("change", () => {
      form.elements.justification.value = "";
      form.elements.before.value = "";
      updateAction(form);
    });
  });
  const clearDropHints = () => board.querySelectorAll(".is-drag-over, .is-drop-before, .is-drop-after").forEach(element => element.classList.remove("is-drag-over", "is-drop-before", "is-drop-after"));
  const requestReason = form => {
    pendingForm = form;
    reasonDialog.returnValue = "";
    reasonDialog.querySelector("textarea").value = "";
    reasonDialog.querySelector("[data-move-description]").textContent = `${form.closest("[data-task]").querySelector("h4").textContent} · ${form.elements.action.selectedOptions[0].textContent}`;
    reasonDialog.showModal();
  };
  reasonDialog.addEventListener("close", () => {
    const form = pendingForm;
    pendingForm = null;
    const reason = reasonDialog.querySelector("textarea").value.trim();
    if (form && reasonDialog.returnValue === "confirm" && reason) {
      form.elements.justification.value = reason;
      form.requestSubmit();
    } else if (form) {
      form.elements.action.value = "";
      form.elements.before.value = "";
      updateAction(form);
      form.closest("details").querySelector("summary").focus();
      announcement.textContent = "Movimentação cancelada.";
    }
  });
  board.addEventListener("submit", event => {
    const form = event.target;
    if (["wait", "block", "cancel", "reopen"].includes(form.elements.action.value) && !form.elements.justification.value.trim()) {
      event.preventDefault();
      requestReason(form);
    } else {
      announcement.textContent = "Aplicando movimentação…";
    }
  });
  board.addEventListener("dragstart", event => {
    if (!event.target.closest("[data-card-handle]")) { event.preventDefault(); return; }
    dragged = event.target.closest("[data-task]");
    event.dataTransfer.setData("text/plain", dragged.dataset.task);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setDragImage(dragged, 30, 20);
    dragged.classList.add("is-dragging");
    announcement.textContent = `Movendo ${dragged.querySelector("h4").textContent}. Solte em uma coluna.`;
  });
  const dropPosition = event => {
    const card = event.target.closest("[data-task]");
    if (!card || card === dragged) return { card: null, before: "" };
    const rect = card.getBoundingClientRect();
    const after = event.clientY > rect.top + rect.height / 2;
    let next = after ? card.nextElementSibling : card;
    if (next === dragged) next = next.nextElementSibling;
    return { card, after, before: next?.dataset.task || "" };
  };
  board.addEventListener("dragover", event => {
    const column = event.target.closest("[data-status]");
    if (!dragged || !column) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    clearDropHints();
    column.classList.add("is-drag-over");
    const { card, after } = dropPosition(event);
    if (card) card.classList.add(after ? "is-drop-after" : "is-drop-before");
    const bounds = board.getBoundingClientRect();
    if (event.clientX > bounds.right - 48) board.scrollLeft += 18;
    else if (event.clientX < bounds.left + 48) board.scrollLeft -= 18;
    const cards = column.querySelector(".project-column-cards");
    const cardBounds = cards.getBoundingClientRect();
    if (event.clientY > cardBounds.bottom - 40) cards.scrollTop += 14;
    else if (event.clientY < cardBounds.top + 40) cards.scrollTop -= 14;
  });
  board.addEventListener("dragleave", event => { if (!board.contains(event.relatedTarget)) clearDropHints(); });
  board.addEventListener("drop", event => {
    const column = event.target.closest("[data-status]");
    if (!dragged || !column) return;
    event.preventDefault();
    clearDropHints();
    if (event.target.closest("[data-task]") === dragged) return;
    const form = dragged.querySelector("form");
    const previous = dragged.closest("[data-status]").dataset.status;
    const target = column.dataset.status;
    const actions = { TODO: "reopen", IN_PROGRESS: "start", WAITING: "wait", BLOCKED: "block", DONE: "done", CANCELLED: "cancel" };
    const action = previous === target ? "" : actions[target];
    if (![...form.elements.action.options].some(option => option.value === action)) {
      announcement.textContent = "Movimentação indisponível para seu perfil ou para o estado atual da atividade. Consulte as opções em Ações da atividade.";
      return;
    }
    form.elements.action.value = action;
    form.elements.justification.value = "";
    updateAction(form);
    form.elements.before.value = dropPosition(event).before;
    if (reasonLabels[action]) requestReason(form);
    else form.requestSubmit();
  });
  board.addEventListener("dragend", () => {
    if (dragged) dragged.classList.remove("is-dragging");
    dragged = null;
    clearDropHints();
  });
})();
