(() => {
  "use strict";
  const sameOriginUrl = value => {
    if (typeof value !== "string" || !value.trim()) return null;
    try {
      const parsed = new URL(value, window.location.origin);
      if ((parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.origin === window.location.origin) {
        return parsed.href;
      }
    } catch { /* Invalid URL */ }
    return null;
  };
  const dependencyPositions = new WeakMap();
  const initializeDependencyPopover = trigger => {
    const popup = document.getElementById(trigger.getAttribute("popovertarget"));
    if (!popup || dependencyPositions.has(popup)) return;
    let closeTimer;
    const position = () => {
      const rect = trigger.getBoundingClientRect();
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - popup.offsetWidth - 8));
      const below = rect.bottom + 6;
      const top = below + popup.offsetHeight <= window.innerHeight - 8 ? below : Math.max(8, rect.top - popup.offsetHeight - 6);
      popup.style.left = `${left}px`;
      popup.style.top = `${top}px`;
    };
    dependencyPositions.set(popup, position);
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
    popup.addEventListener("focusin", () => clearTimeout(closeTimer));
    popup.addEventListener("focusout", leave);
    popup.addEventListener("toggle", () => {
      if (popup.matches(":popover-open")) position();
    });
  };
  // Shared listeners avoid retaining cards removed by a board refresh.
  const repositionDependencies = () => {
    document.querySelectorAll(".project-dependency-popover:popover-open").forEach(popup => dependencyPositions.get(popup)?.());
  };
  window.addEventListener("resize", repositionDependencies);
  document.addEventListener("scroll", repositionDependencies, true);
  // The hovered card lifts with a transition after the popover opens; follow its trigger.
  document.addEventListener("transitionend", repositionDependencies, true);
  document.querySelectorAll("[data-dependency-trigger]").forEach(initializeDependencyPopover);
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
    const setProp = (name, value) => {
      if (viewport.style.getPropertyValue(name) !== value) viewport.style.setProperty(name, value);
    };
    const updateBounds = () => {
      const top = (placeholder.hidden ? viewport : placeholder).getBoundingClientRect().top + window.scrollY;
      const layout = viewport.querySelector(".project-gantt-layout");
      const previousRowHeight = layout ? viewport.style.getPropertyValue("--gantt-row-height") : "";
      const surrounding = layout ? [...viewport.children].filter(child => child !== layout).reduce((height, child) => {
        const style = getComputedStyle(child);
        if (style.display === "none") return height;
        return height + child.getBoundingClientRect().height + (parseFloat(style.marginTop) || 0) + (parseFloat(style.marginBottom) || 0);
      }, 0) : 0;
      const rect = workspace.getBoundingClientRect();
      const bar = document.querySelector(".management-main > .topbar");
      const barBottom = bar?.getBoundingClientRect().bottom || 0;
      const winW = window.innerWidth;
      const winH = window.innerHeight;
      setProp("--project-viewport-top", `${Math.ceil(top)}px`);
      if (layout) {
        const geometry = window.GanttGroups.dimensions(viewport);
        // Leave room for the date header and at least eight task rows in the normal view.
        setProp("--project-gantt-min-height", `${Math.ceil(surrounding + geometry.headerHeight + 8 * geometry.rowHeight + 14)}px`);
        if (previousRowHeight && previousRowHeight !== `${geometry.rowHeight}px`) viewport.dispatchEvent(new Event("gantt-dimensions-change"));
      }
      const left = Math.max(0, rect.left);
      const right = Math.min(winW, rect.right);
      const upper = Math.max(0, Math.min(winH, barBottom));
      setProp("--project-workspace-left", `${left}px`);
      setProp("--project-workspace-top", `${upper}px`);
      setProp("--project-workspace-width", `${Math.max(0, right - left)}px`);
      setProp("--project-workspace-height", `${winH - upper}px`);
    };
    let boundsFrame = 0;
    const scheduleBounds = () => {
      if (boundsFrame) return;
      boundsFrame = requestAnimationFrame(() => {
        boundsFrame = 0;
        updateBounds();
      });
    };
    const setMode = (next, shouldPersist = true) => {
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
      if (shouldPersist) persist();
    };
    expand.addEventListener("click", () => { setMode(mode === "normal" ? "workspace" : "normal"); expand.focus({ preventScroll: true }); });
    const observer = new ResizeObserver(scheduleBounds);
    observer.observe(workspace);
    observer.observe(viewport.parentElement);
    viewport.querySelectorAll(".project-view-toolbar, .project-gantt-legend, .project-gantt-selection").forEach(element => observer.observe(element));
    const topbar = document.querySelector(".management-main > .topbar");
    if (topbar) observer.observe(topbar);
    window.addEventListener("resize", scheduleBounds);
    window.addEventListener("scroll", scheduleBounds, { passive: true });
    window.addEventListener("pagehide", persist);
    viewport.addEventListener("project-view-save-request", persist);
    setMode(["workspace", "fullscreen"].includes(saved?.mode) ? "workspace" : "normal", false);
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
  // Secondary commands retain their original handlers, including after editor controls are cloned.
  document.querySelectorAll("[data-gantt-more]").forEach(menu => {
    menu.addEventListener("click", event => {
      if (event.target.closest(".action-menu-popup button")) {
        menu.querySelector(".action-menu-popup:popover-open")?.hidePopover();
      }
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
    const timeline = document.querySelector(".project-timeline");
    if (timeline) timeline.ganttCollapsedIds = [...collapsed];
    hierarchyRows.forEach(row => { row.hidden = ancestors.get(row.dataset.hierarchyRow).some(id => collapsed.has(id)); });
    toggles.forEach(button => {
      const expanded = !collapsed.has(button.dataset.hierarchyToggle);
      button.setAttribute("aria-expanded", String(expanded));
      button.setAttribute("aria-label", interpolate(expanded ? gettext("Collapse %(value0)s") : gettext("Expand %(value0)s"), {value0: button.dataset.title}, true));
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
        const safeTaskUrl = sameOriginUrl(task.url);
        const link = document.createElement(safeTaskUrl ? "a" : "span");
        if (safeTaskUrl) link.href = safeTaskUrl;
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
      const root = host.closest(".project-timeline");
      let pageRows = tasks;
      const rowWindow = new window.GanttRowWindow(root, () => document.dispatchEvent(new Event("project-hierarchy-change")));
      pageRows = rowWindow.slice(tasks);
      const geometry = window.GanttGroups.dimensions(root);
      const editorSource = document.getElementById("project-gantt-editor-data");
      const dependenciesSource = document.getElementById("project-gantt-dependencies-data");
      let cachedDependencies = null;
      try {
        if (editorSource) cachedDependencies = JSON.parse(editorSource.textContent).dependencies || [];
        else if (dependenciesSource) cachedDependencies = JSON.parse(dependenciesSource.textContent) || [];
      } catch { cachedDependencies = null; }
      const chartAbort = new AbortController();
      root.ganttCleanup = () => chartAbort.abort();
      const originalDocAdd = document.addEventListener;
      document.addEventListener = function (type, listener, opts) {
        const wrapped = typeof opts === "boolean" ? { capture: opts, signal: chartAbort.signal } : { ...(opts || {}), signal: chartAbort.signal };
        return originalDocAdd.call(this, type, listener, wrapped);
      };
      let chart;
      try {
        chart = new window.Gantt(host, pageRows.map(task => ({ ...task, dependencies: task.dependencies.filter(id => pageRows.some(row => row.id === id)) })), {
          view_mode: "Week", language: window.govticLocale.language.split('-')[0], readonly: true,
          ...geometry.options,
          container_height: Math.min(480, geometry.headerHeight + tasks.length * geometry.rowHeight + 18),
          infinite_padding: false, scroll_to: tasks.reduce((start, task) => task.start < start ? task.start : start, tasks[0].start),
          today_button: false, auto_move_label: false,
          is_weekend: day => workingExceptions.has(dateKey(day)) ? !workingExceptions.get(dateKey(day)) : [0, 6].includes(day.getDay()),
          readonly_dates: true, readonly_progress: true, move_dependencies: false,
          holidays: { "var(--gantt-weekend-color)": "weekend", "var(--gov-danger-soft)": exceptions.filter(item => !item.working).map(item => ({ date: item.date, name: item.label })) },
          popup: false,
        });
      } finally {
        document.addEventListener = originalDocAdd;
      }
      const decorateBars = () => {
        host.querySelectorAll(".bar-wrapper").forEach(wrapper => {
          const task = byId.get(wrapper.dataset.id);
          wrapper.classList.toggle("project-group", task.group);
          wrapper.classList.toggle("project-overdue", task.overdue);
          wrapper.classList.toggle("project-critical", task.critical);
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
        window.GanttGroups.render(host, pageRows.map(task => byId.get(task.id)));
        if (cachedDependencies) window.GanttDependencies.render(chart, cachedDependencies, id => byId.get(id)?.name || id, false, { interactive: false });
        list.style.height = `${chart.$container.clientHeight}px`;
        // Both panes use the same header and row heights, including after zooming.
        window.GanttGroups.syncRows(list, chart.$container);
        if (selectedId) selectTask(selectedId);
      };
      const zoom = root.querySelector("[data-gantt-zoom-controls]");
      zoom.hidden = false;
      let factor = 1;
      const zoomButtons = [];
      for (const [label, text, value] of [[gettext("Zoom out"), "−", -0.25], [gettext("Reset zoom"), "100%", 0], [gettext("Zoom in"), "+", 0.25]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ui-button ui-button-small ui-button-secondary";
        button.textContent = text; button.title = label; button.setAttribute("aria-label", label);
        if (value) {
          button.classList.add("ui-button-icon");
          window.GovActionUI.setIcon(button, value < 0 ? "zoom_out" : "zoom_in", label);
        }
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
      root.addEventListener("gantt-dimensions-change", () => {
        if (root.classList.contains("gantt-is-editing")) return;
        const position = [chart.$container.scrollLeft, chart.$container.scrollTop];
        chart.update_options({ ...window.GanttGroups.dimensions(root).options, view_mode: chart.options.view_mode, column_width: chart.options.column_width });
        decorateBars();
        [chart.$container.scrollLeft, chart.$container.scrollTop] = position;
      });
      const listHeading = list.querySelector(".project-gantt-list-heading");
      const listRows = new Map([...list.querySelectorAll("[data-gantt-row]")].map(row => [row.dataset.ganttRow, row]));
      const updateList = () => list.replaceChildren(listHeading, ...pageRows.map(task => listRows.get(task.id)).filter(Boolean));
      updateList();
      decorateBars();
      document.addEventListener("project-hierarchy-change", () => {
        const activeEl = document.activeElement;
        const focusedToggleId = activeEl?.closest?.("[data-hierarchy-toggle]")?.dataset?.hierarchyToggle || null;
        const focusedBarId = activeEl?.closest?.(".bar-wrapper")?.dataset?.id || null;
        const visibleIds = new Set(hierarchyRows.filter(row => !row.hidden).map(row => row.dataset.hierarchyRow));
        pageRows = rowWindow.slice(tasks.filter(task => visibleIds.has(task.id)));
        const pageIds = new Set(pageRows.map(task => task.id));
        const visibleTasks = pageRows.map(task => ({
          ...task, dependencies: task.dependencies.filter(id => pageIds.has(id)),
        }));
        if (selectedId && !visibleIds.has(selectedId)) {
          selectedId = ancestors.get(selectedId).find(id => visibleIds.has(id)) || null;
        }
        const left = chart.$container.scrollLeft;
        const geometry = window.GanttGroups.dimensions(root);
        chart.options.container_height = Math.min(480, geometry.headerHeight + visibleTasks.length * geometry.rowHeight + 18);
        chart.$container.scrollLeft = 0;
        chart.refresh(visibleTasks);
        updateList();
        root.ganttColumns?.render(list, pageRows.map(task => byId.get(task.id)).filter(Boolean));
        rowWindow.changed = false;
        chart.$container.scrollLeft = left;
        list.scrollTop = chart.$container.scrollTop;
        decorateBars();
        if (focusedToggleId) {
          list.querySelector(`[data-hierarchy-toggle="${CSS.escape(focusedToggleId)}"]`)?.focus({ preventScroll: true });
        } else if (focusedBarId) {
          const bar = [...host.querySelectorAll(".bar-wrapper")].find(item => item.dataset.id === focusedBarId);
          (bar || host)?.focus({ preventScroll: true });
        }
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
  const statusPicker = document.querySelector("[data-board-status-picker]");
  if (statusPicker) {
    statusPicker.hidden = false;
    statusPicker.querySelector("select").addEventListener("change", event => {
      const column = document.getElementById(event.target.value);
      if (!column) return;
      column.scrollIntoView({block: "nearest", inline: "nearest"});
      column.focus({preventScroll: true});
    });
  }
  const announcement = document.querySelector("[data-board-announcement]");
  const announce = (message, error = false) => {
    announcement.classList.toggle("is-error", error);
    announcement.textContent = message;
    if (error) announcement.scrollIntoView({ block: "nearest", inline: "nearest" });
  };
  let dragged = null;
  let dropHandled = false;
  let pendingForm = null;
  // Cards move as soon as they are dropped; the server confirms in the background.
  let pendingMove = null;
  const moveCard = (card, container, next) => GovKanban.moveCard(card, container, next, "[data-status]");
  const revertMove = () => {
    if (pendingMove) moveCard(pendingMove.card, pendingMove.parent, pendingMove.next);
    pendingMove = null;
  };
  const tones = { danger: "error", success: "success" };
  async function refreshBoard(url) {
    const safeUrl = sameOriginUrl(url);
    if (!safeUrl) throw new Error(gettext("Invalid response. Refresh the board to check the move."));
    const response = await fetch(safeUrl, { headers: { Accept: "text/html" } }).catch(() => null);
    const doc = response?.ok && !response.redirected ? new DOMParser().parseFromString(await response.text(), "text/html") : null;
    const nextBoard = doc?.querySelector("[data-project-board]");
    if (!nextBoard) { window.location.assign(safeUrl); return; }
    const scroll = GovKanban.scrollState(board);
    window.GovActionUI?.dispose(board);
    board.replaceChildren(...nextBoard.childNodes);
    board.dataset.version = nextBoard.dataset.version;
    GovKanban.restoreScroll(board, scroll);
    board.querySelectorAll("[data-task]").forEach(initializeCard);
    board.querySelectorAll(".project-card-form").forEach(initializeForm);
    window.GovActionUI?.initialize(board);
    for (const selector of [".project-summary", ".project-schedule-summary"]) {
      const current = document.querySelector(selector);
      const updated = doc.querySelector(selector);
      if (current && updated) {
        window.GovActionUI?.dispose(current);
        current.replaceWith(updated);
        window.GovActionUI?.initialize(updated);
      }
    }
    doc.querySelectorAll("#flash-messages .ui-alert").forEach(alert => {
      const tone = [...alert.classList].find(name => name.startsWith("ui-alert-") && name !== "ui-alert-dismissible")?.slice(9);
      window.govticToast?.(alert.textContent.trim(), tones[tone] || "info");
    });
    history.replaceState(null, "", safeUrl);
  }
  const reasonDialog = document.querySelector("[data-move-dialog]");
  const updateAction = form => {
    const option = form.elements.target_status.selectedOptions[0];
    const required = option.dataset.reasonRequired === "true";
    const reason = form.querySelector("[data-action-reason]");
    reason.hidden = !form.elements.target_status.value;
    reason.querySelector("label").textContent = required ? gettext("Reason (required)") : gettext("Reason");
    form.elements.justification.required = required;
    form.elements.justification.disabled = !form.elements.target_status.value;
    const button = form.querySelector("[data-action-submit]");
    button.disabled = option.disabled;
    window.GovActionUI.setIcon(button, "next", option.textContent);
    form.querySelector("[data-action-help]").textContent = option.dataset.warnings || "";
  };
  const initializeForm = form => {
    updateAction(form);
    form.elements.target_status.addEventListener("change", () => {
      form.elements.justification.value = "";
      form.elements.before.value = "";
      updateAction(form);
    });
  };
  board.querySelectorAll(".project-card-form").forEach(initializeForm);
  const clearDropHints = () => board.querySelectorAll(".is-drag-over, .is-drop-before, .is-drop-after").forEach(element => element.classList.remove("is-drag-over", "is-drop-before", "is-drop-after"));
  const reasonForm = reasonDialog?.querySelector("form");
  const reasonTextarea = reasonDialog?.querySelector("textarea");
  reasonTextarea?.addEventListener("input", () => reasonTextarea.setCustomValidity(""));
  reasonForm?.addEventListener("submit", event => {
    if (event.submitter?.value === "cancel") return;
    if (!reasonTextarea.value.trim()) {
      event.preventDefault();
      reasonTextarea.setCustomValidity(gettext("Please state the justification for the action."));
      reasonTextarea.reportValidity();
      reasonTextarea.focus();
    }
  });
  const requestReason = form => {
    pendingForm = form;
    reasonDialog.returnValue = "";
    reasonTextarea.value = "";
    reasonTextarea.setCustomValidity("");
    reasonDialog.querySelector("[data-move-description]").textContent = `${form.closest("[data-task]").querySelector("h4").textContent} · ${form.elements.target_status.selectedOptions[0].textContent}`;
    reasonDialog.showModal();
  };
  reasonDialog.addEventListener("close", () => {
    const form = pendingForm;
    pendingForm = null;
    const reason = reasonTextarea.value.trim();
    if (form && reasonDialog.returnValue === "confirm" && reason) {
      form.elements.justification.value = reason;
      form.requestSubmit();
    } else if (form) {
      revertMove();
      form.elements.target_status.value = "";
      form.elements.before.value = "";
      updateAction(form);
      form.closest("details").querySelector("summary").focus();
      announce(gettext("Move cancelled."));
    }
  });
  let submitting = false;
  board.addEventListener("submit", async event => {
    event.preventDefault();
    if (submitting || loadingCards) return;
    const form = event.target;
    if (form.elements.target_status.selectedOptions[0].dataset.reasonRequired === "true" && !form.elements.justification.value.trim()) {
      requestReason(form);
    } else {
      const actionUrl = sameOriginUrl(form.getAttribute("action"));
      if (!actionUrl) {
        revertMove();
        announce(gettext("Could not apply move."), true);
        return;
      }
      submitting = true;
      board.setAttribute("aria-busy", "true");
      form.closest(".project-card")?.setAttribute("aria-busy", "true");
      announce(gettext("Applying move..."));
      try {
        const response = await fetch(actionUrl, {
          method: "POST",
          body: new FormData(form),
          headers: { Accept: "application/json" },
        });
        if (!response.headers.get("Content-Type")?.includes("application/json")) {
          throw new Error(gettext("Unable to confirm the move. Refresh the board and check your session before trying again."));
        }
        const result = await response.json().catch(() => null);
        if (!result || typeof result !== "object") {
          throw new Error(gettext("Invalid response. Refresh the board to check the move."));
        }
        if (!response.ok) throw new Error(result.message || gettext("Could not apply move."));
        const nextUrl = sameOriginUrl(result.url);
        if (!nextUrl) throw new Error(gettext("Invalid response. Refresh the board to check the move."));
        const task = form.closest("[data-task]").dataset.task;
        pendingMove = null;
        await refreshBoard(nextUrl);
        announce(result.message);
        const moved = board.querySelector(`[data-task="${CSS.escape(task)}"]`);
        (moved?.querySelector("summary") || moved?.querySelector("h4 a"))?.focus();
      } catch (error) {
        revertMove();
        announce(error instanceof TypeError
          ? gettext("Connection failure. Unable to confirm the move. Refresh the board before trying again.")
          : error.message, true);
      } finally {
        submitting = false;
        board.removeAttribute("aria-busy");
        form.closest(".project-card")?.removeAttribute("aria-busy");
      }
    }
  });
  const initializeCard = card => {
    card.querySelectorAll("[data-dependency-trigger]").forEach(initializeDependencyPopover);
    if (!card.querySelector("[data-card-handle]")) return;
    card.draggable = true;
    card.querySelectorAll("a").forEach(link => { link.draggable = false; });
    // The whole card drags; only text entry and the open dependency popover stay native.
    card.addEventListener("pointerdown", event => {
      card.draggable = !event.target.closest("input, select, textarea, [contenteditable], [popover]");
    });
  };
  board.querySelectorAll("[data-task]").forEach(initializeCard);
  let loadingCards = false;
  board.addEventListener("click", async event => {
    const link = event.target.closest("[data-board-more]");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (loadingCards || submitting) return;
    loadingCards = true;
    link.setAttribute("aria-disabled", "true");
    const column = link.closest("[data-status]");
    column.setAttribute("aria-busy", "true");
    announce(gettext("Loading tasks..."));
    try {
      const moreUrl = sameOriginUrl(link.href);
      if (!moreUrl) throw new Error(gettext("Unable to load tasks. Refresh the board and check your session."));
      const response = await fetch(moreUrl, { headers: { Accept: "text/html" } });
      if (!response.ok || response.redirected) throw new Error(gettext("Unable to load tasks. Refresh the board and check your session."));
      const document = new DOMParser().parseFromString(await response.text(), "text/html");
      const nextBoard = document.querySelector("[data-project-board]");
      if (!nextBoard) throw new Error(gettext("Unable to load tasks. Refresh the board and check your session."));
      if (nextBoard.dataset.version !== board.dataset.version) {
        // Never combine pages from different task/visibility snapshots.
        window.location.reload();
        return;
      }
      const nextColumn = [...nextBoard.querySelectorAll("[data-status]")].find(item => item.dataset.status === column.dataset.status);
      if (!nextColumn) throw new Error(gettext("Unable to load tasks. Refresh the board and check your session."));
      const existing = new Set([...board.querySelectorAll("[data-task]")].map(card => card.dataset.task));
      const cards = [...nextColumn.querySelectorAll("[data-task]")].filter(card => !existing.has(card.dataset.task));
      for (const card of cards) {
        column.querySelector(".project-column-cards").append(card);
        initializeCard(card);
        card.querySelectorAll(".project-card-form").forEach(initializeForm);
        window.GovActionUI?.initialize(card);
      }
      column.dataset.nextTask = nextColumn.dataset.nextTask;
      const more = nextColumn.querySelector("[data-board-more]");
      if (more) link.setAttribute("href", more.getAttribute("href")); else link.remove();
      cards[0]?.querySelector("h4 a")?.focus({ preventScroll: true });
      announce(gettext("Tasks loaded."));
    } catch (error) {
      announce(error.message || gettext("Unable to load tasks. Please try again."), true);
    } finally {
      loadingCards = false;
      link.removeAttribute("aria-disabled");
      column.removeAttribute("aria-busy");
    }
  });
  board.addEventListener("dragstart", event => {
    const card = event.target.closest("[data-task]");
    if (submitting || loadingCards || !card?.draggable || !card.querySelector("[data-card-handle]")) { event.preventDefault(); return; }
    dragged = card;
    dropHandled = false;
    event.dataTransfer.setData("text/plain", dragged.dataset.task);
    event.dataTransfer.effectAllowed = "move";
    dragged.classList.add("is-dragging");
    announce(interpolate(gettext("Moving %(value0)s, drop it in a column."), {value0: dragged.querySelector("h4").textContent}, true));
  });
  const dropPosition = event => {
    const column = event.target.closest("[data-status]");
    const cards = [...column.querySelectorAll("[data-task]")].filter(card => card !== dragged);
    const next = cards.find(card => {
      const rect = card.getBoundingClientRect();
      return event.clientY <= rect.top + rect.height / 2;
    });
    return { card: next || cards.at(-1), after: !next, before: next?.dataset.task || column.dataset.nextTask || "" };
  };
  board.addEventListener("dragover", event => {
    const column = event.target.closest("[data-status]");
    if (!dragged || !column) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const { card, after } = dropPosition(event);
    const hint = after ? "is-drop-after" : "is-drop-before";
    if (!column.classList.contains("is-drag-over") || board.querySelector(".is-drop-before, .is-drop-after") !== (card || null) || (card && !card.classList.contains(hint))) {
      clearDropHints();
      column.classList.add("is-drag-over");
      if (card) card.classList.add(hint);
    }
    GovKanban.edgeScroll(board, event, column.querySelector(".project-column-cards"));
  });
  board.addEventListener("dragleave", event => { if (!board.contains(event.relatedTarget)) clearDropHints(); });
  board.addEventListener("drop", event => {
    const column = event.target.closest("[data-status]");
    if (!dragged || !column) return;
    event.preventDefault();
    clearDropHints();
    if (event.target.closest("[data-task]") === dragged) return;
    dropHandled = true;
    const form = dragged.querySelector("form");
    const previous = dragged.closest("[data-status]").dataset.status;
    const target = column.dataset.status;
    const action = previous === target ? "" : target;
    const option = [...form.elements.target_status.options].find(option => option.value === action);
    if (!option || option.disabled) {
      announce(option?.dataset.denial || gettext("You do not have permission for this move. Check the options in Task actions."), true);
      return;
    }
    form.elements.target_status.value = action;
    form.elements.justification.value = "";
    updateAction(form);
    const position = dropPosition(event);
    form.elements.before.value = position.before;
    const card = dragged;
    // Firefox may skip dragend once the source node moves, so settle it here.
    card.classList.remove("is-dragging");
    dragged = null;
    pendingMove = { card, parent: card.parentElement, next: card.nextElementSibling };
    moveCard(card, column.querySelector(".project-column-cards"), position.after ? null : position.card);
    if (option.dataset.reasonRequired === "true") requestReason(form);
    else form.requestSubmit();
  });
  board.addEventListener("dragend", () => {
    if (dragged && !dropHandled) announce(gettext("Move cancelled."));
    if (dragged) dragged.classList.remove("is-dragging");
    dragged = null;
    clearDropHints();
  });
})();
