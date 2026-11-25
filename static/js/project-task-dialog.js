(() => {
  "use strict";
  const viewport = document.querySelector("[data-project-viewport]");
  if (!viewport) return;
  const taskPath = /\/tasks\/[0-9a-f-]{36}\/(?:edit\/)?$/i;
  let dialog, body, status, closeButton, currentURL, origin, dirty = false, changed = false, busy = false;
  const pending = () => viewport.dataset.ganttPending === "true";
  const say = message => { status.textContent = message; };
  const mayLeave = () => !dirty || window.confirm(gettext("Discard unsaved changes from this form?"));
  // The dialog uses the shared ui-dialog pattern: native showModal() traps
  // focus and dialog.js dismisses on backdrop click. All close paths run
  // through the native "close" event so the cleanup stays in one place.
  function requestClose() {
    if (busy || !mayLeave()) return;
    if (window.govticDialog) window.govticDialog.close(dialog.id);
    else dialog.close();
  }
  function prepare(content) {
    content.querySelectorAll("script").forEach(script => script.remove());
    content.querySelectorAll("a[href]").forEach(link => {
      if (link.getAttribute("href").startsWith("#")) return;
      const url = new URL(link.getAttribute("href"), currentURL);
      link.href = url.href;
      if (!taskPath.test(url.pathname) && !url.pathname.endsWith("/download/")) {
        link.target = "_blank"; link.rel = "noopener";
      }
    });
    if (pending()) {
      const warning = document.createElement("div");
      warning.className = "ui-alert ui-alert-info";
      warning.textContent = gettext("There are pending changes in Gantt. Apply or discard the draft before saving changes to the details.");
      const back = document.createElement("button");
      back.type = "button"; back.className = "ui-button ui-button-small ui-button-secondary";
      back.textContent = gettext("Back to schedule"); back.addEventListener("click", requestClose);
      warning.append(back); content.prepend(warning);
      content.querySelectorAll("form button, form input:not([type=hidden]), form select, form textarea").forEach(control => { control.disabled = true; });
      content.querySelectorAll("a[href]").forEach(link => {
        if (new URL(link.href).pathname.endsWith("/edit/")) link.setAttribute("aria-disabled", "true");
      });
    }
    content.querySelectorAll("form").forEach(form => {
      form.action = new URL(form.getAttribute("action") || currentURL, currentURL).href;
    });
    window.GovActionUI?.dispose(body);
    body.dispatchEvent(new CustomEvent("htmx:beforeCleanupElement", { bubbles: true, detail: { elt: body } }));
    body.replaceChildren(content);
    window.htmx?.process?.(body);
    window.GovActionUI?.initialize(body);
    body.dispatchEvent(new CustomEvent("htmx:load", { bubbles: true, detail: { elt: body } }));
    body.scrollTop = 0;
    dialog.scrollTop = 0;
  }
  function closeOpenPopover(target) {
    if (!body) return false;
    const selector = "details.workflow-action[open], details.sensitive-action[open], details.action-panel[open], details.filter-options[open], details[open]:not(.form-section):not(.panel)";
    const focused = target?.closest?.(selector);
    const details = (focused && body.contains(focused) ? focused : null) || body.querySelector(selector);
    if (!details) return false;
    details.open = false;
    if (details.classList.contains("action-panel")) {
      details.hidden = true;
      const trigger = details.id ? body.querySelector(`[aria-controls="${CSS.escape(details.id)}"]`) : null;
      trigger?.setAttribute("aria-expanded", "false");
      (trigger?.closest(".ui-menu")?.querySelector("button") || closeButton)?.focus({ preventScroll: true });
    } else {
      details.querySelector("summary")?.focus({ preventScroll: true });
    }
    return true;
  }
  async function load(url, form = null, submitter = null) {
    if (busy) return;
    if (form && pending()) { say(gettext("Apply or discard Gantt's draft before editing the details.")); return; }
    busy = true; closeButton.disabled = true;
    body.inert = true; body.setAttribute("aria-busy", "true"); say(gettext("Loading…"));
    try {
      const options = { credentials: "same-origin", headers: { "X-Project-Dialog": "1" } };
      if (form) { options.method = "POST"; options.body = new FormData(form, submitter); }
      const response = await fetch(url, options);
      if (!response.ok) throw new Error(response.status === 403 ? gettext("You're not allowed to take this action.") : gettext("Unable to load or save task. Try again."));
      const document = new DOMParser().parseFromString(await response.text(), "text/html");
      const content = document.querySelector("[data-project-task-content]");
      if (!content) throw new Error(gettext("Unexpected response. Check your session before you try again."));
      const errors = [...content.querySelectorAll("[data-error-message]")];
      if (form && errors.length && !content.hasAttribute("data-form-invalid")) {
        say(errors.map(error => error.textContent.trim()).join(" · "));
        return;
      }
      currentURL = response.url || url;
      if (form && !content.hasAttribute("data-form-invalid")) changed = true;
      dirty = Boolean(form && content.hasAttribute("data-form-invalid"));
      prepare(content);
      say(content.hasAttribute("data-form-invalid") ? gettext("Correct the fields indicated to save.") : "");
    } catch (error) {
      say(error instanceof TypeError ? gettext("Connection failure. Check if the operation was saved before attempting again.") : error.message);
    } finally {
      busy = false; closeButton.disabled = false;
      body.inert = false; body.removeAttribute("aria-busy");
      (body.querySelector("[data-error-summary], .is-invalid, [aria-invalid=true]") || closeButton).focus({ preventScroll: true });
    }
  }
  function open(link) {
    origin = link; currentURL = link.href; dirty = false; changed = false;
    dialog = document.createElement("dialog");
    dialog.id = "project-task-dialog";
    dialog.className = "ui-dialog ui-dialog-lg project-task-dialog";
    dialog.setAttribute("aria-labelledby", "project-task-dialog-title");
    dialog.innerHTML = '<div class="project-task-dialog-header ui-dialog-header"><h2 id="project-task-dialog-title"></h2><button type="button" class="ui-button ui-button-secondary" data-task-dialog-close></button></div><div class="project-task-dialog-status" role="status" aria-live="polite"></div><div class="project-task-dialog-body"></div>';
    dialog.querySelector("#project-task-dialog-title").textContent = gettext("Task details");
    body = dialog.querySelector(".project-task-dialog-body");
    status = dialog.querySelector("[role=status]");
    closeButton = dialog.querySelector("[data-task-dialog-close]");
    closeButton.textContent = viewport.querySelector("#project-gantt") ? gettext("Back to schedule") : gettext("Back to the board");
    window.GovActionUI?.setIcon(closeButton, "back", closeButton.textContent);
    closeButton.addEventListener("click", requestClose);
    dialog.addEventListener("close", () => {
      window.GovActionUI?.dispose(dialog);
      dialog.dispatchEvent(new CustomEvent("htmx:beforeCleanupElement", { bubbles: true, detail: { elt: dialog } }));
      dialog.remove(); dialog = null; dirty = false;
      origin?.focus({ preventScroll: true });
      if (changed) {
        viewport.dispatchEvent(new CustomEvent("project-view-save-request"));
        window.location.reload();
      }
    });
    dialog.addEventListener("cancel", event => {
      event.preventDefault();
      if (closeOpenPopover(document.activeElement)) return;
      requestClose();
    });
    // Keep editor shortcuts and board form submission handlers outside the detail dialog while preserving Tab focus trap.
    dialog.addEventListener("keydown", event => {
      if (event.key === "Tab") return;
      if (event.key === "Escape" && closeOpenPopover(event.target)) {
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      event.stopPropagation();
    });
    dialog.addEventListener("input", () => { dirty = true; });
    dialog.addEventListener("change", () => { dirty = true; });
    let backdropDown = false;
    const isOutsideDialog = event => {
      const rect = dialog.getBoundingClientRect?.();
      if (!rect) return true;
      return event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
    };
    dialog.addEventListener("pointerdown", event => {
      backdropDown = event.target === dialog && isOutsideDialog(event);
    });
    dialog.addEventListener("click", event => {
      if (event.target === dialog) {
        const isBackdrop = backdropDown && isOutsideDialog(event);
        backdropDown = false;
        if (!isBackdrop) { event.stopPropagation(); return; }
        // Backdrop click: dialog.js dismisses ui-dialog dialogs; keep the
        // unsaved-changes guard before letting the event reach it.
        if (busy || !mayLeave()) event.stopPropagation();
        return;
      }
      backdropDown = false;
      const target = event.target.closest("a[href]");
      if (!target || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      if (target.getAttribute("href").startsWith("#")) {
        event.preventDefault(); event.stopPropagation();
        const field = body.querySelector(`#${CSS.escape(target.getAttribute("href").slice(1))}`);
        field?.scrollIntoView({ block: "center" }); field?.focus({ preventScroll: true });
        return;
      }
      const url = new URL(target.href);
      if (url.origin !== location.origin || !taskPath.test(url.pathname)) return;
      event.preventDefault(); event.stopPropagation();
      if (pending() && url.pathname.endsWith("/edit/")) { say(gettext("Apply or discard Gantt's draft before editing the details.")); return; }
      if (mayLeave()) load(url.href);
    });
    dialog.addEventListener("submit", event => {
      event.preventDefault(); event.stopPropagation();
      const form = event.target;
      const url = new URL(form.action);
      if (url.origin !== location.origin || !/\/tasks\/[0-9a-f-]{36}\//i.test(url.pathname)) { say(gettext("This action is not available in the task details.")); return; }
      const confirmation = event.submitter?.dataset.confirm;
      if (confirmation && !window.confirm(confirmation)) return;
      load(url.href, form, event.submitter);
    });
    viewport.append(dialog); dialog.showModal(); load(currentURL);
  }
  viewport.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link || link.closest("dialog") || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || !taskPath.test(url.pathname)) return;
    event.preventDefault(); open(link);
  });
  window.addEventListener("beforeunload", event => {
    if (dirty || busy) { event.preventDefault(); event.returnValue = ""; }
  });
})();
