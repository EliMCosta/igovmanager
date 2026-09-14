(() => {
  "use strict";
  document.querySelectorAll("[data-dependency-trigger]").forEach(trigger => {
    const popup = document.getElementById(trigger.getAttribute("popovertarget"));
    let closeTimer;
    const position = () => {
      const rect = trigger.getBoundingClientRect();
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - popup.offsetWidth - 8));
      const below = rect.bottom + 6;
      const top = below + popup.offsetHeight <= window.innerHeight - 8 ? below : Math.max(8, rect.top - popup.offsetHeight - 6);
      popup.style.left = `${left}px`;
      popup.style.top = `${top}px`;
    };
    const show = () => {
      clearTimeout(closeTimer);
      popup.showPopover();
      position();
    };
    const leave = () => {
      closeTimer = setTimeout(() => {
        if (!trigger.matches(":hover, :focus") && !popup.matches(":hover, :focus-within")) popup.hidePopover();
      }, 150);
    };
    trigger.addEventListener("mouseenter", show);
    trigger.addEventListener("focus", show);
    trigger.addEventListener("mouseleave", leave);
    trigger.addEventListener("blur", leave);
    // Hover/focus may already have opened the list before a click or tap.
    trigger.addEventListener("click", event => { event.preventDefault(); show(); });
    popup.addEventListener("mouseenter", () => clearTimeout(closeTimer));
    popup.addEventListener("mouseleave", leave);
    popup.addEventListener("toggle", () => {
      if (popup.matches(":popover-open")) position();
    });
    const reposition = () => { if (popup.matches(":popover-open")) position(); };
    window.addEventListener("resize", reposition);
    document.addEventListener("scroll", reposition, true);
  });
  document.querySelectorAll("[data-project-viewport]").forEach(viewport => {
    const expand = viewport.querySelector("[data-project-expand]");
    if (!expand) return;
    const message = viewport.querySelector("[data-project-expand-message]");
    const originalLabel = expand.getAttribute("aria-label");
    const storageKey = `project-view:${viewport.dataset.projectViewport || location.pathname}`;
    const workspace = viewport.closest(".management-main") || viewport.closest(".management-content") || document.body;
    const placeholder = document.createElement("div");
    placeholder.hidden = true;
    placeholder.setAttribute("aria-hidden", "true");
    viewport.before(placeholder);
    expand.hidden = false;
    // The justification dialog must remain interactive when background siblings are inert.
    const moveDialog = document.querySelector("[data-move-dialog]");
    if (viewport.querySelector("[data-project-board]") && moveDialog) viewport.append(moveDialog);
    let mode = "normal", background = [], saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(storageKey) || "null"); } catch { /* A new view still works without session storage. */ }
    const scrollElements = () => [viewport, ...viewport.querySelectorAll(".project-board, .project-column-cards, .gantt-container, [data-gantt-list]")];
    const capture = () => ({
      mode, scroll: scrollElements().map(element => [element.scrollLeft, element.scrollTop]),
      compact: viewport.querySelector("[data-board-compact]")?.checked,
      page: [window.scrollX, window.scrollY],
      focus: viewport.querySelector("a:focus")?.getAttribute("href"),
      gantt: viewport.querySelector("#project-gantt") && !document.getElementById("project-gantt-editor-data") ? {
        scale: viewport.querySelector("[data-gantt-scale]")?.value,
        collapsed: [...viewport.querySelectorAll("[data-hierarchy-toggle][aria-expanded=false]")].map(button => button.dataset.hierarchyToggle),
        selected: viewport.querySelector("[data-gantt-row].is-selected")?.dataset.ganttRow,
      } : null,
    });
    const persist = () => {
      document.dispatchEvent(new CustomEvent("project-view-save"));
      try { sessionStorage.setItem(storageKey, JSON.stringify(capture())); }
      catch { if (message) message.textContent = gettext("The browser does not allow saving the preview in this session. It will not be restored after reloading."); }
    };
    const updateBounds = () => {
      const top = placeholder.hidden ? viewport.getBoundingClientRect().top + window.scrollY : placeholder.getBoundingClientRect().top + window.scrollY;
      viewport.style.setProperty("--project-viewport-top", `${Math.ceil(top)}px`);
      const layout = viewport.querySelector(".project-gantt-layout");
      if (layout) {
        const surrounding = [...viewport.children].filter(child => child !== layout).reduce((height, child) => {
          const style = getComputedStyle(child);
          return height + child.getBoundingClientRect().height + (parseFloat(style.marginTop) || 0) + (parseFloat(style.marginBottom) || 0);
        }, 0);
        viewport.style.setProperty("--project-gantt-min-height", `${Math.ceil(surrounding + 202)}px`);
      }
      const rect = workspace.getBoundingClientRect();
      const bar = document.querySelector(".management-main > .topbar");
      const left = Math.max(0, rect.left);
      const right = Math.min(window.innerWidth, rect.right);
      const upper = Math.max(0, Math.min(window.innerHeight, bar?.getBoundingClientRect().bottom || 0));
      viewport.style.setProperty("--project-workspace-left", `${left}px`);
      viewport.style.setProperty("--project-workspace-top", `${upper}px`);
      viewport.style.setProperty("--project-workspace-width", `${Math.max(0, right - left)}px`);
      viewport.style.setProperty("--project-workspace-height", `${window.innerHeight - upper}px`);
    };
    const setMode = next => {
      const scroll = scrollElements().map(element => [element, element.scrollLeft, element.scrollTop]);
      if (mode === "normal" && next !== "normal") {
        placeholder.style.height = `${viewport.getBoundingClientRect().height}px`;
        placeholder.hidden = false;
      }
      background.forEach(([element, inert]) => { element.inert = inert; });
      background = [];
      if (next !== "normal") {
        let branch = viewport;
        const boundary = viewport.closest(".management-content") || workspace;
        while (branch !== boundary && branch.parentElement) {
          for (const sibling of branch.parentElement.children) {
            if (sibling !== branch) { background.push([sibling, sibling.inert]); sibling.inert = true; }
          }
          branch = branch.parentElement;
        }
      }
      mode = next;
      viewport.dataset.projectViewMode = mode;
      placeholder.hidden = mode === "normal";
      document.documentElement.classList.toggle("project-view-expanded", mode !== "normal");
      const label = mode === "normal" ? originalLabel : gettext("Collapse");
      expand.querySelector("[data-action-label]").textContent = label;
      expand.setAttribute("aria-label", label);
      expand.title = label;
      window.GovActionUI?.updateLabel(expand, label);
      expand.setAttribute("aria-pressed", String(mode !== "normal"));
      updateBounds();
      scroll.forEach(([element, left, top]) => { element.scrollLeft = left; element.scrollTop = top; });
      persist();
    };
    expand.addEventListener("click", () => { setMode(mode === "normal" ? "workspace" : "normal"); expand.focus({ preventScroll: true }); });
    const observer = new ResizeObserver(() => requestAnimationFrame(updateBounds));
    observer.observe(workspace);
    observer.observe(viewport.parentElement);
    viewport.querySelectorAll(".project-view-toolbar, .project-gantt-legend, .project-gantt-selection").forEach(element => observer.observe(element));
    const topbar = document.querySelector(".management-main > .topbar");
    if (topbar) observer.observe(topbar);
    window.addEventListener("resize", updateBounds);
    window.addEventListener("scroll", updateBounds, { passive: true });
    window.addEventListener("pagehide", persist);
    viewport.addEventListener("project-view-save-request", persist);
    setMode(["workspace", "fullscreen"].includes(saved?.mode) ? "workspace" : "normal");
    window.addEventListener("load", restore, { once: true });
    function restore() {
      if (!saved) return;
      if (saved.gantt) {
        const scale = viewport.querySelector("[data-gantt-scale]");
        if (scale && saved.gantt.scale) { scale.value = saved.gantt.scale; scale.dispatchEvent(new Event("change")); }
        viewport.querySelectorAll("[data-hierarchy-toggle]").forEach(button => {
          if (saved.gantt.collapsed.includes(button.dataset.hierarchyToggle)) button.click();
        });
        [...viewport.querySelectorAll("[data-gantt-locate]")].find(button => button.dataset.ganttLocate === saved.gantt.selected)?.click();
      }
      const compact = viewport.querySelector("[data-board-compact]");
      if (compact && typeof saved.compact === "boolean") { compact.checked = saved.compact; compact.dispatchEvent(new Event("change")); }
      requestAnimationFrame(() => {
        scrollElements().forEach((element, index) => {
          const position = saved.scroll?.[index];
          if (position) { element.scrollLeft = position[0]; element.scrollTop = position[1]; }
        });
        if (saved.page) window.scrollTo(...saved.page);
        if (saved.focus) [...viewport.querySelectorAll("a")].find(link => link.getAttribute("href") === saved.focus)?.focus({ preventScroll: true });
        saved = null;
      });
    }
    if (document.readyState === "complete") restore();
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
      const dateFormat = new Intl.DateTimeFormat(window.govticLocale.language, { day: "2-digit", month: "short", year: "numeric" });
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
        owner.textContent = interpolate(gettext("%(value0)s · Priority %(value1)s · %(value2)s% completed"), {value0: task.assignee_name, value1: task.priority_label.toLowerCase(), value2: task.progress}, true);
        selection.replaceChildren(link, status, dates, owner);
        if (task.overdue || task.blocked_by_dependency) {
          const warning = document.createElement("span");
          warning.className = "project-text-overdue";
          warning.textContent = [task.overdue && gettext("Late"), task.blocked_start && gettext("Start dependency pending"), task.blocked_finish && gettext("Finish dependency pending")].filter(Boolean).join(" · ");
          selection.append(warning);
        }
      };
      const chart = new window.Gantt(host, tasks, {
        view_mode: "Week", language: window.govticLocale.language.split('-')[0], readonly: true,
        bar_height: 14, padding: 34, upper_header_height: 36, lower_header_height: 30,
        container_height: Math.min(480, 76 + tasks.length * 48 + 18),
        infinite_padding: false, scroll_to: tasks.reduce((start, task) => task.start < start ? task.start : start, tasks[0].start),
        today_button: false, auto_move_label: false,
        is_weekend: day => workingExceptions.has(dateKey(day)) ? !workingExceptions.get(dateKey(day)) : [0, 6].includes(day.getDay()),
        readonly_dates: true, readonly_progress: true, move_dependencies: false,
        holidays: { "var(--gov-bg-strong)": "weekend", "var(--gov-danger-soft)": exceptions.filter(item => !item.working).map(item => ({ date: item.date, name: escapeLabel(item.label) })) },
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
          wrapper.setAttribute("aria-label", interpolate(gettext("%(value0)s, %(value1)s, %(value2)s to %(value3)s. See details"), {value0: task.name, value1: task.status_label, value2: formatDate(task.start), value3: formatDate(task.end)}, true));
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
        window.GanttGroups.render(host, rawTasks);
        if (editorData) window.GanttDependencies.render(chart, JSON.parse(editorData.textContent).dependencies, id => rawTasks.find(task => task.id === id)?.name || id);
        list.style.height = `${chart.$container.clientHeight}px`;
        if (selectedId) selectTask(selectedId);
      };
      const root = host.closest(".project-timeline");
      const zoom = document.createElement("div");
      zoom.className = "gantt-navigation-buttons";
      zoom.setAttribute("role", "group");
      zoom.setAttribute("aria-label", gettext("Zoom"));
      let factor = 1;
      const zoomButtons = [];
      for (const [label, text, value] of [[gettext("Zoom out"), "−", -0.25], [gettext("Reset zoom"), "100%", 0], [gettext("Zoom in"), "+", 0.25]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ui-button ui-button-small ui-button-secondary";
        button.textContent = text; button.title = label; button.setAttribute("aria-label", label);
        button.dataset.ganttZoom = String(value);
        button.addEventListener("click", () => {
          const container = root.querySelector(".gantt-container");
          const previous = factor;
          const center = container ? container.scrollLeft + container.clientWidth / 2 : 0;
          factor = value ? Math.min(2, Math.max(0.5, factor + value)) : 1;
          zoomButtons[0].disabled = factor === 0.5;
          zoomButtons[1].textContent = `${Math.round(factor * 100)}%`;
          zoomButtons[2].disabled = factor === 2;
          root.ganttZoom.redraw();
          const updated = root.querySelector(".gantt-container");
          if (updated) updated.scrollLeft = center * factor / previous - updated.clientWidth / 2;
        });
        zoomButtons.push(button); zoom.append(button);
      }
      root.querySelector("[data-gantt-scale]").parentElement.append(zoom);
      root.ganttZoom = {
        apply(target) {
          const width = (target.config.view_mode.column_width || 45) * factor;
          if (target.config.column_width === width) return;
          target.options.column_width = width;
          target.$container.scrollLeft = 0;
          target.change_view_mode(undefined, true);
        },
        redraw() { this.apply(chart); decorateBars(); },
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
        chart.options.container_height = Math.min(480, 76 + visibleTasks.length * 31 + 18);
        chart.$container.scrollLeft = 0;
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
        chart.options.column_width = null;
        // The old pixel offset may lie outside the dates in the new scale.
        chart.$container.scrollLeft = 0;
        chart.change_view_mode(event.target.value);
        root.ganttZoom.apply(chart);
        decorateBars();
        if (selectedId) chart.set_scroll_position(byId.get(selectedId).start);
      });
      document.querySelector("[data-gantt-today]").addEventListener("click", () => chart.scroll_current());
      document.querySelector("[data-gantt-start]").addEventListener("click", () => chart.set_scroll_position(chart.options.scroll_to));
    }
  }
  const filters = document.querySelector("[data-project-filters]");
  if (filters) {
    document.querySelectorAll("[data-project-tabs] a").forEach(link => {
      if (/\/(work|kanban|gantt)\/$/.test(link.pathname)) link.search = window.location.search;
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
    wait: gettext("Reason for waiting"),
    block: gettext("Reason for blocking"),
    cancel: gettext("Reason for cancellation"),
    reopen: gettext("Reason for reopening"),
  };
  const updateAction = form => {
    const action = form.elements.action.value;
    const reasonLabel = reasonLabels[action];
    const reason = form.querySelector("[data-action-reason]");
    reason.hidden = !reasonLabel;
    reason.querySelector("label").textContent = reasonLabel ? interpolate(gettext("%(value0)s (required)"), {value0: reasonLabel}, true) : gettext("Reason");
    form.elements.justification.required = Boolean(reasonLabel);
    form.elements.justification.placeholder = reasonLabel ? gettext("Explain why") : "";
    form.elements.justification.disabled = !reasonLabel;
    const button = form.querySelector("[data-action-submit]");
    button.disabled = form.elements.action.selectedOptions[0].disabled;
    button.textContent = button.disabled ? gettext("Select an action") : action ? form.elements.action.selectedOptions[0].textContent : gettext("Move to the end");
    button.classList.toggle("ui-button-destructive", action === "cancel");
    button.classList.toggle("ui-button-secondary", action !== "cancel");
    form.querySelector("[data-action-help]").textContent = button.disabled
      ? gettext("Choose an action to change the task status.")
      : action === "cancel"
      ? gettext("The task will be marked as cancelled. The card will continue in the project history.")
      : action ? gettext("Change the task status and move the card to the corresponding column.")
        : gettext("Move the card to the end of the current column without changing its status.");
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
      announcement.textContent = gettext("Move cancelled.");
    }
  });
  let submitting = false;
  board.addEventListener("submit", async event => {
    event.preventDefault();
    if (submitting) return;
    const form = event.target;
    if (["wait", "block", "cancel", "reopen"].includes(form.elements.action.value) && !form.elements.justification.value.trim()) {
      requestReason(form);
    } else {
      submitting = true;
      board.setAttribute("aria-busy", "true");
      announcement.textContent = gettext("Applying move...");
      try {
        const response = await fetch(form.getAttribute("action"), {
          method: "POST",
          body: new FormData(form),
          headers: { Accept: "application/json" },
        });
        if (!response.headers.get("Content-Type")?.includes("application/json")) {
          throw new Error(gettext("Unable to confirm the move. Refresh the board and check your session before trying again."));
        }
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || gettext("Could not apply move."));
        if (typeof result.url !== "string" || !result.url) throw new Error(gettext("Invalid response. Refresh the board to check the move."));
        window.location.assign(result.url);
      } catch (error) {
        announcement.textContent = error instanceof TypeError
          ? gettext("Connection failure. Unable to confirm the move. Refresh the board before trying again.")
          : error.message;
      } finally {
        submitting = false;
        board.removeAttribute("aria-busy");
      }
    }
  });
  board.querySelectorAll("[data-task]").forEach(card => {
    if (!card.querySelector("[data-card-handle]")) return;
    card.draggable = true;
    card.querySelectorAll("h4 a").forEach(link => { link.draggable = false; });
    // Leave form controls and text selection inside the actions panel native.
    card.addEventListener("pointerdown", event => {
      card.draggable = !event.target.closest("details, button, input, select, textarea, a:not(h4 a), [contenteditable]");
    });
  });
  board.addEventListener("dragstart", event => {
    const card = event.target.closest("[data-task]");
    if (submitting || !card?.draggable || !card.querySelector("[data-card-handle]")) { event.preventDefault(); return; }
    dragged = card;
    event.dataTransfer.setData("text/plain", dragged.dataset.task);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setDragImage(dragged, 30, 20);
    dragged.classList.add("is-dragging");
    announcement.textContent = interpolate(gettext("Moving %(value0)s, drop it in a column."), {value0: dragged.querySelector("h4").textContent}, true);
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
    if (![...form.elements.action.options].some(option => option.value === action && !option.disabled)) {
      announcement.textContent = previous === "TODO" && target === "WAITING"
        ? gettext("The task needs to be in progress before waiting. To register an impediment before starting, use Locked and inform the reason.")
        : gettext("Unavailable move to your profile or the current status of the task. Please refer to the options in Task Actions.");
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
