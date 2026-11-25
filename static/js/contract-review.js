(() => {
  "use strict";
  const form = document.querySelector("form[data-contract-review]");
  if (!form) return;
  const start = form.elements.period_start;
  const end = form.elements.period_end;
  const period = () => `${start.value}/${end.value}`;
  const measurements = form.elements.measurements;
  const reload = form.querySelector('[name="action"][value="load_measurements"]');
  const error = form.querySelector("[data-measurement-error]");
  const missing = form.querySelector("[data-unmeasured-indicators]");
  const statusRegion = form.querySelector("[data-measurement-status]");
  const save = form.querySelector('.form-actions-sticky button[type="submit"]');
  const defaultErrorText = error.textContent;
  let controller;
  let loadingPeriod = null;
  let submitting = false;
  let loadedPeriod = period();
  let selectedValues = new Set(Array.from(measurements.selectedOptions, option => option.value));
  measurements.addEventListener("change", () => {
    selectedValues = new Set(Array.from(measurements.selectedOptions, option => option.value));
  });
  const load = async () => {
    const targetPeriod = period();
    controller?.abort();
    const current = new AbortController();
    controller = current;
    loadingPeriod = targetPeriod;
    measurements.disabled = true;
    if (reload) {
      reload.disabled = true;
      reload.classList.add("is-loading");
    }
    save.disabled = true;
    measurements.setAttribute("aria-busy", "true");
    error.hidden = true;
    missing.hidden = true;
    try {
      const url = new URL(form.getAttribute("action") || window.location.href, window.location.href);
      url.searchParams.set("measurement_options", "1");
      url.searchParams.set("period_start", start.value);
      url.searchParams.set("period_end", end.value);
      const response = await fetch(url, {signal: current.signal, credentials: "same-origin"});
      const data = await response.json().catch(() => null);
      if (controller !== current) return;
      if (!response.ok) {
        error.textContent = (data && data.error) || defaultErrorText;
        error.hidden = false;
        return;
      }
      measurements.replaceChildren();
      for (const item of data.options) {
        measurements.add(new Option(item.label, item.value, false, selectedValues.has(item.value)));
      }
      selectedValues = new Set(Array.from(measurements.selectedOptions, option => option.value));
      const missingSpan = missing?.querySelector("span");
      if (missingSpan) missingSpan.textContent = data.unmeasured_indicators.join(", ");
      missing.hidden = !data.unmeasured_indicators.length;
      if (statusRegion) {
        const count = data.options.length;
        const msg = typeof window.ngettext === "function"
          ? window.ngettext("%(count)s eligible measurement loaded.", "%(count)s eligible measurements loaded.", count).replace("%(count)s", String(count))
          : `${count} eligible measurements loaded.`;
        statusRegion.textContent = msg;
      }
      loadedPeriod = targetPeriod;
    } catch (failure) {
      if (failure.name !== "AbortError") {
        error.textContent = defaultErrorText;
        error.hidden = false;
      }
    } finally {
      if (controller === current) {
        loadingPeriod = null;
        measurements.disabled = false;
        if (reload) {
          reload.disabled = false;
          reload.classList.remove("is-loading");
        }
        save.disabled = submitting;
        measurements.removeAttribute("aria-busy");
      }
    }
  };
  const summary = form.querySelector("[data-monitoring-summary]");
  const {gross_amount: gross, recommendation} = form.elements;
  const dateLabel = value => {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
    const parsed = new Date(`${value}T00:00:00Z`);
    if (Number.isNaN(parsed.getTime())) return value;
    return window.govticLocale?.date(parsed, {dateStyle: "short", timeZone: "UTC"}) || value;
  };
  function updateSummary() {
    if (!summary) return;
    const values = [
      start.value && end.value && start.value <= end.value && `${dateLabel(start.value)} – ${dateLabel(end.value)}`,
      window.govticLocale?.moneyInput(gross.value),
      recommendation.value && recommendation.selectedOptions[0].textContent,
    ].filter(Boolean);
    summary.textContent = values.join(" · ");
    summary.hidden = !values.length;
  }
  form.addEventListener("input", updateSummary);
  form.addEventListener("change", updateSummary);
  updateSummary();
  start.addEventListener("change", load);
  end.addEventListener("change", load);
  reload.addEventListener("click", event => { event.preventDefault(); load(); });
  form.addEventListener("submit", event => {
    if (submitting) {
      event.preventDefault();
      return;
    }
    const currentPeriod = period();
    if (loadedPeriod !== currentPeriod) {
      event.preventDefault();
      if (loadingPeriod !== currentPeriod) load();
      return;
    }
    submitting = true;
    save.disabled = true;
  });
})();
