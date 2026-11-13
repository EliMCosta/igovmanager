(() => {
  "use strict";
  const actions = { TODO: "reopen", IN_PROGRESS: "start", WAITING: "wait", BLOCKED: "block", DONE: "done", CANCELLED: "cancel" };
  const reasons = new Set(["wait", "block", "cancel", "reopen"]);
  let root = document.querySelector("[data-work-board]");
  if (!root) return;
  let busy = false;
  let dragged = null;
  const announce = (message, error = false) => {
    const announcement = root.querySelector("[data-work-announcement]");
    announcement.classList.toggle("is-error", error);
    announcement.textContent = message;
    if (error) announcement.scrollIntoView({ block: "nearest", inline: "nearest" });
  };
  const clearDrag = () => {
    root.querySelectorAll(".is-dragging, .is-drag-over, .is-drop-before").forEach(node => {
      node.classList.remove("is-dragging", "is-drag-over", "is-drop-before");
    });
  };
  // Cards move as soon as they are dropped; the server confirms in the background.
  const moveCard = (card, container, next) => GovKanban.moveCard(card, container, next, "[data-work-column]");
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
    if (metrics && updatedMetrics) {
      window.GovActionUI?.dispose(metrics);
      metrics.replaceWith(updatedMetrics);
      window.GovActionUI?.initialize(updatedMetrics);
    }
    const scroll = GovKanban.scrollState(root.querySelector(".project-board"));
    window.GovActionUI?.dispose(root);
    root.replaceWith(replacement);
    root = replacement;
    initialize();
    window.GovActionUI?.initialize(root);
    GovKanban.restoreScroll(root.querySelector(".project-board"), scroll);
  }
  async function save(form, data, revert) {
    const card = form.closest("[data-work-card]");
    card?.setAttribute("aria-busy", "true");
    setBusy(true);
    announce(gettext("Saving move..."));
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST", body: data, headers: { "X-Board-Request": "1" },
      });
      if (response.redirected || !response.headers.get("Content-Type")?.includes("application/json")) {
        throw new Error(gettext("Unable to confirm the move. Refresh the board before trying again."));
      }
      const result = await response.json();
      if (response.ok || response.status === 409) {
        await refresh();
        root.tabIndex = -1;
        root.focus({ preventScroll: true });
      } else revert?.();
      announce(result.message || gettext("Could not move card."), !response.ok);
    } catch (error) {
      revert?.();
      // fetch rejects with a TypeError whose message is the browser's raw English text.
      announce(error instanceof TypeError ? gettext("Connection failure. Refresh the board before trying again.") : error.message, true);
      root.querySelector("[data-work-refresh]").hidden = false;
    } finally {
      card?.removeAttribute("aria-busy");
      setBusy(false);
      clearDrag();
    }
  }
  function updateForm(form) {
    if (root.dataset.workBoard === "tasks") {
      const select = form.elements.target_status || form.elements.namedItem("action");
      const required = form.elements.target_status ? select.selectedOptions[0]?.dataset.reasonRequired === "true" : reasons.has(select.value);
      form.querySelector("[data-work-reason]").hidden = !form.elements.target_status && !required;
      form.elements.justification.required = required;
      form.elements.justification.disabled = !form.elements.target_status && !required;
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
        announce(gettext("Board updated."));
      } catch (error) {
        announce(error instanceof TypeError ? gettext("Connection failure. Refresh the board before trying again.") : error.message, true);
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
      const reference = event.target.closest("[data-work-card]");
      const hint = root.dataset.workBoard === "scrum" && reference !== dragged ? reference : null;
      if (!column.classList.contains("is-drag-over") || root.querySelector(".is-drop-before") !== hint) {
        root.querySelectorAll(".is-drag-over, .is-drop-before").forEach(node => node.classList.remove("is-drag-over", "is-drop-before"));
        column.classList.add("is-drag-over");
        hint?.classList.add("is-drop-before");
      }
      GovKanban.edgeScroll(root.querySelector(".project-board"), event);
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
      const reference = event.target.closest("[data-work-card]");
      const origin = [card.parentElement, card.nextElementSibling];
      const revert = () => moveCard(card, ...origin);
      if (root.dataset.workBoard === "tasks") {
        const select = form.elements.target_status || form.elements.namedItem("action");
        const action = form.elements.target_status ? column.dataset.workColumn : actions[column.dataset.workColumn];
        const option = [...select.options].find(option => option.value === action);
        if (column === card.closest("[data-work-column]")) { announce(gettext("Move cancelled.")); return; }
        if (!option || option.disabled) {
          announce(option?.dataset.denial || gettext("This move is not available in the current status."), true); return;
        }
        data.set(select.name, action);
        card.classList.remove("is-dragging");
        moveCard(card, column.querySelector(".project-column-cards"), reference);
        if (form.elements.target_status ? option.dataset.reasonRequired === "true" : reasons.has(action)) {
          setBusy(true);
          const reason = await justification();
          setBusy(false);
          if (reason === null) { revert(); return; }
          data.set("justification", reason);
        }
      } else {
        if (![...form.elements.destination.options].some(option => option.value === column.dataset.workColumn)) {
          announce(gettext("Reopen the delivery before transferring it to another sprint."), true); return;
        }
        if (reference === card) return;
        data.set("destination", column.dataset.workColumn);
        data.set("before", reference ? reference.dataset.workCard : "");
        card.classList.remove("is-dragging");
        moveCard(card, column.querySelector(".project-column-cards"), reference);
      }
      await save(form, data, revert);
    });
    root.addEventListener("dragend", () => { dragged = null; clearDrag(); });
  }
  initialize();
})();
