(() => {
  "use strict";
  const element = document.getElementById("session-lifetime");
  if (!element) return;
  const config = JSON.parse(element.textContent);
  const dialog = document.getElementById("session-dialog");
  const nodes = Object.create(null);
  const find = name => (nodes[name] ||= dialog.querySelector(`[data-session-${name}]`));
  let idle = Date.now() + config.idle * 1000;
  let absolute = Date.now() + config.absolute * 1000;
  let expired = false;
  let pending = null;
  let checking = false;
  // The server already recorded activity for the navigation that rendered this page.
  const activityInterval = Math.min(60000, Math.max(1000, (config.idle - config.warning) * 500));
  let lastActivity = Date.now();
  let dismissedUntil = 0;
  const allowedSubmissions = new WeakSet();
  const verifyingForms = new WeakSet();
  const open = () => { if (!dialog.open) dialog.showModal(); };
  const close = () => { if (dialog.open) dialog.close(); };
  const clearPaletteRecents = () => window.govticClearPaletteRecents?.(); // app.js loads first
  const clearFeedback = () => {
    for (const name of ["error", "account", "signed-out", "confirmed"]) find(name).hidden = true;
  };
  const render = () => {
    const now = Date.now();
    const remaining = Math.min(idle, absolute) - now;
    if (!dialog.open && !expired && remaining > config.warning * 1000) return;
    const wasExpired = expired;
    expired ||= remaining <= 0;
    if (expired && !wasExpired) clearPaletteRecents();
    const absoluteWarning = absolute - now <= config.warning * 1000;
    find("warning").hidden = expired || absoluteWarning;
    find("absolute").hidden = expired || !absoluteWarning;
    find("expired").hidden = !expired;
    find("continue").hidden = expired || absoluteWarning;
    find("dismiss").hidden = expired;
    find("login").hidden = !expired && !absoluteWarning;
    find("check").hidden = !expired && !absoluteWarning;
    if (expired || (remaining <= config.warning * 1000 && now >= dismissedUntil)) open();
  };
  const requestStatus = async (activity, retryTimeout = false) => {
    const signal = AbortSignal.timeout(10000);
    try {
      const response = await fetch(config.url, {
        method: activity ? "POST" : "GET", credentials: "same-origin", cache: "no-store", signal,
        // A passive GET may finish while WebKit is loading the next document.
        keepalive: !activity,
        headers: activity ? {"X-CSRFToken": config.csrf} : {},
      });
      if (response.status === 401 || response.status === 403) {
        clearPaletteRecents();
        clearFeedback(); find("signed-out").hidden = false;
        expired = true; render(); return false;
      }
      if (!response.ok || response.redirected) throw new Error("Session check failed");
      const state = await response.json();
      if (state.user !== config.user) {
        clearPaletteRecents();
        clearFeedback();
        expired = true; find("account").hidden = false; render(); return false;
      }
      idle = Date.now() + state.idle * 1000;
      absolute = Date.now() + state.absolute * 1000;
      config.csrf = state.csrf;
      // Login rotates CSRF. Keep existing form values, files and editor state in memory.
      document.querySelectorAll('input[name="csrfmiddlewaretoken"]').forEach(input => { input.value = state.csrf; });
      expired = false;
      clearFeedback(); find("confirmed").hidden = !checking;
      if (activity) lastActivity = Date.now();
      if (Math.min(idle, absolute) - Date.now() > config.warning * 1000) close();
      render();
      return true;
    } catch {
      if (retryTimeout && signal.aborted && !expired) return requestStatus(activity);
      clearFeedback();
      find("error").hidden = false; open(); return false;
    }
  };
  const status = (activity = false, {retryTimeout = false} = {}) => {
    if (!pending) pending = requestStatus(activity, retryTimeout).finally(() => { pending = null; });
    return pending;
  };
  // Seed CSRF from the server; no credentials or form contents go into browser storage.
  config.csrf = document.querySelector('input[name="csrfmiddlewaretoken"]')?.value;
  for (const name of ["pointerdown", "keydown", "input", "wheel", "touchmove"]) {
    document.addEventListener(name, event => {
      if (!event.isTrusted || expired || dialog.contains(event.target)) return;
      // Dismissing a local dialog must also work when the session endpoint is offline.
      const submitter = event.target.closest?.("button, input[type=submit], input[type=image]");
      if (submitter?.form?.method === "dialog") return;
      if (Date.now() - lastActivity >= activityInterval) void status(true);
    }, {capture: true, passive: true});
  }
  const verify = async (activity = false) => {
    if (checking) return;
    const trigger = find(activity ? "continue" : "check");
    const restoreFocus = document.activeElement === trigger;
    checking = true;
    clearFeedback(); find("checking").hidden = false;
    find("check-ready").hidden = true;
    find("check-pending").hidden = false;
    for (const name of ["check", "continue"]) {
      find(name).disabled = true;
      find(name).setAttribute("aria-busy", "true");
    }
    try {
      if (await status(activity) && activity) { dismissedUntil = 0; close(); }
    } finally {
      checking = false; find("checking").hidden = true;
      find("check-ready").hidden = false;
      find("check-pending").hidden = true;
      for (const name of ["check", "continue"]) {
        find(name).disabled = false;
        find(name).removeAttribute("aria-busy");
      }
      // Disabling the focused button moves focus to body. Restore its place
      // only while this dialog remains open and the user has not moved on.
      if (restoreFocus && dialog.open && [document.body, dialog].includes(document.activeElement)) {
        const target = [trigger, find("check"), find("continue"), find("login")]
          .find(control => !control.disabled && control.getClientRects().length);
        target?.focus();
      }
    }
  };
  find("continue").addEventListener("click", () => { void verify(true); });
  find("check").addEventListener("click", () => { void verify(); });
  find("dismiss").addEventListener("click", () => { dismissedUntil = Date.now() + 30000; close(); });
  dialog.addEventListener("cancel", event => {
    if (expired) event.preventDefault();
    else dismissedUntil = Date.now() + 30000;
  });
  // Check before navigation so an expired native POST cannot discard the open form.
  document.addEventListener("submit", async event => {
    const form = event.target;
    const method = (form.getAttribute?.("method") || form.method || "get").toLowerCase();
    if (method === "dialog" || method === "get" || form.matches?.("[data-client-only]")) return;
    if (allowedSubmissions.has(form)) { allowedSubmissions.delete(form); return; }
    event.preventDefault(); event.stopImmediatePropagation();
    if (expired) { render(); return; }
    if (verifyingForms.has(form)) return;
    verifyingForms.add(form);
    try {
      // A failed background heartbeat must not consume the user's submission.
      // Recheck the session before sending any form data, including after a transient failure.
      if (pending) await pending;
      if (expired) return;
      // The native request records activity on the server; this check only needs
      // the current identity, remaining lifetime and CSRF token.
      if (await status(false, {retryTimeout: true})) {
        allowedSubmissions.add(form);
        form.requestSubmit(event.submitter);
      }
    } finally {
      verifyingForms.delete(form);
    }
  }, true);
  document.addEventListener("htmx:beforeOnLoad", event => {
    const xhr = event.detail.xhr;
    const target = xhr.getResponseHeader("HX-Redirect");
    if (xhr.getResponseHeader("X-Session-Expired") || (target && new URL(target, location.href).pathname === new URL(find("login").href).pathname)) {
      event.preventDefault(); clearPaletteRecents(); expired = true; render();
    }
  });
  window.addEventListener("focus", () => { void status(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void status(); });
  setInterval(render, 1000);
  setInterval(() => { if (!document.hidden) void status(); }, 30000);
  render();
})();
