(() => {
  "use strict";
  const actions = { TODO: "reopen", IN_PROGRESS: "start", WAITING: "wait", BLOCKED: "block", DONE: "done", CANCELLED: "cancel" };
  const reasons = new Set(["wait", "block", "cancel", "reopen"]);
  let root = document.querySelector("[data-work-board]");
  if (!root) return;
  let busy = false;
  let dragged = null;
  const announce = message => { root.querySelector("[data-work-announcement]").textContent = message; };
  const clearDrag = () => {
    root.querySelectorAll(".is-dragging, .is-drag-over, .is-drop-before").forEach(node => {
      node.classList.remove("is-dragging", "is-drag-over", "is-drop-before");
    });
  };
  const collapsedKey = () => `work-board-collapsed:${root.dataset.workBoard}`;
  const readCollapsed = () => {
    try { return new Set(JSON.parse(localStorage.getItem(collapsedKey()) || "[]")); }
    catch { return new Set(); }
  };
  let collapsed = readCollapsed();
  const applyCollapsed = () => {
    root.querySelectorAll("[data-work-column]").forEach(column => {
      const isCollapsed = collapsed.has(column.dataset.workColumn);
      column.classList.toggle("is-collapsed", isCollapsed);
      column.querySelector("[data-work-collapse]")?.setAttribute("aria-expanded", String(!isCollapsed));
    });
  };
  const setBusy = value => {
    busy = value;
    root.setAttribute("aria-busy", String(value));
    root.querySelectorAll('button[type="submit"], [data-work-refresh]').forEach(button => { button.disabled = value; });
  };
  async function refresh(url = window.location.href) {
    const response = await fetch(url, { headers: { "X-Board-Request": "1" } });
    if (!response.ok || response.redirected) throw new Error(gettext("Unable to update the board. Reload the page."));
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    const replacement = doc.querySelector("[data-work-board]");
    if (!replacement || replacement.dataset.workBoard !== root.dataset.workBoard) throw new Error(gettext("Unable to update the board. Reload the page."));
    const metrics = document.querySelector("[data-work-metrics]");
    const updatedMetrics = doc.querySelector("[data-work-metrics]");
    if (metrics && updatedMetrics) metrics.replaceWith(updatedMetrics);
    const scroll = root.querySelector(".project-board").scrollLeft;
    const positions = new Map([...root.querySelectorAll("[data-work-column]")].map(column => [column.dataset.workColumn, column.querySelector(".project-column-cards").scrollTop]));
    root.replaceWith(replacement);
    root = replacement;
    initialize();
    root.querySelector(".project-board").scrollLeft = scroll;
    root.querySelectorAll("[data-work-column]").forEach(column => { column.querySelector(".project-column-cards").scrollTop = positions.get(column.dataset.workColumn) || 0; });
  }
  async function save(form, data) {
    setBusy(true);
    announce(gettext("Saving drive..."));
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST", body: data, headers: { "X-Board-Request": "1" },
      });
      if (response.redirected || !response.headers.get("Content-Type")?.includes("application/json")) {
        throw new Error(gettext("Unable to confirm drive. Update frame before trying again."));
      }
      const result = await response.json();
      if (response.ok || response.status === 409) {
        await refresh();
        root.tabIndex = -1;
        root.focus({ preventScroll: true });
      }
      announce(result.message || gettext("Could not move card."));
    } catch (error) {
      announce(error.message || gettext("Connection failure. Update the frame before trying again."));
      root.querySelector("[data-work-refresh]").hidden = false;
    } finally {
      setBusy(false);
      clearDrag();
    }
  }
  function updateForm(form) {
    if (root.dataset.workBoard === "tasks") {
      const required = reasons.has(form.elements.namedItem("action").value);
      form.querySelector("[data-work-reason]").hidden = !required;
      form.elements.justification.required = required;
      form.elements.justification.disabled = !required;
    } else {
      const destination = form.elements.destination.value;
      for (const option of form.elements.before.options) {
        option.hidden = option.disabled = Boolean(option.value && option.dataset.destination !== destination);
      }
      if (form.elements.before.selectedOptions[0]?.disabled) form.elements.before.value = "";
    }
  }
  async function justification() {
    const dialog = root.querySelector("[data-work-dialog]");
    dialog.querySelector("textarea").value = "";
    dialog.returnValue = "";
    return new Promise(resolve => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm" ? dialog.querySelector("textarea").value : null), { once: true });
      dialog.showModal();
    });
  }
  function initialize() {
    applyCollapsed();
    root.querySelectorAll("[data-work-form]").forEach(updateForm);
    root.querySelectorAll('[data-work-card][draggable="true"] a').forEach(link => { link.draggable = false; });
    root.addEventListener("change", event => {
      const form = event.target.closest("[data-work-form]");
      if (form) updateForm(form);
    });
    root.addEventListener("submit", event => {
      const form = event.target.closest("[data-work-form]");
      if (!form) return;
      event.preventDefault();
      if (!busy && form.reportValidity()) save(form, new FormData(form));
    });
    root.addEventListener("click", async event => {
      const toggle = event.target.closest("[data-work-collapse]");
      if (toggle) {
        if (collapsed.has(toggle.dataset.workCollapse)) collapsed.delete(toggle.dataset.workCollapse);
        else collapsed.add(toggle.dataset.workCollapse);
        try { localStorage.setItem(collapsedKey(), JSON.stringify([...collapsed])); } catch { /* Collapsed columns are a convenience; the board works without storage. */ }
        applyCollapsed();
        return;
      }
      const link = event.target.closest("[data-work-more], [data-work-refresh]");
      if (!link) return;
      event.preventDefault();
      if (busy) return;
      setBusy(true);
      try {
        await refresh(link.href || window.location.href);
        if (link.href) history.replaceState(null, "", link.href);
        announce(gettext("Frame updated."));
      } catch (error) {
        announce(error.message);
      } finally { setBusy(false); }
    });
    root.addEventListener("dragstart", event => {
      const card = event.target.closest('[data-work-card][draggable="true"]');
      if (busy || !card || event.target.closest("form, summary")) { event.preventDefault(); return; }
      dragged = card;
      event.dataTransfer.setData("text/plain", card.dataset.workCard);
      event.dataTransfer.effectAllowed = "move";
      card.classList.add("is-dragging");
    });
    root.addEventListener("dragover", event => {
      const column = event.target.closest("[data-work-column]");
      if (!dragged || busy || !column) return;
      event.preventDefault();
      clearDrag();
      column.classList.add("is-drag-over");
      const reference = event.target.closest("[data-work-card]");
      if (root.dataset.workBoard === "scrum" && reference && reference !== dragged) reference.classList.add("is-drop-before");
      const board = root.querySelector(".project-board");
      const bounds = board.getBoundingClientRect();
      if (event.clientX > bounds.right - 48) board.scrollLeft += 18;
      if (event.clientX < bounds.left + 48) board.scrollLeft -= 18;
    });
    root.addEventListener("drop", async event => {
      const card = dragged;
      const column = event.target.closest("[data-work-column]");
      if (!card || !column || busy) return;
      event.preventDefault();
      dragged = null;
      clearDrag();
      const form = card.querySelector("[data-work-form]");
      const data = new FormData(form);
      if (root.dataset.workBoard === "tasks") {
        const action = actions[column.dataset.workColumn];
        if (column === card.closest("[data-work-column]") || ![...form.elements.namedItem("action").options].some(option => option.value === action)) {
          announce(gettext("Movement unavailable for this situation.")); return;
        }
        data.set("action", action);
        if (reasons.has(action)) {
          setBusy(true);
          const reason = await justification();
          setBusy(false);
          if (reason === null) return;
          data.set("justification", reason);
        }
      } else {
        if (![...form.elements.destination.options].some(option => option.value === column.dataset.workColumn)) {
          announce(gettext("Reopen the delivery before transferring it to another sprint.")); return;
        }
        const reference = event.target.closest("[data-work-card]");
        if (reference === card) return;
        data.set("destination", column.dataset.workColumn);
        data.set("before", reference ? reference.dataset.workCard : "");
      }
      await save(form, data);
    });
    root.addEventListener("dragend", () => { dragged = null; clearDrag(); });
  }
  initialize();
})();
