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
  const save = form.querySelector('.form-actions-sticky button[type="submit"]');
  let controller;
  let loadedPeriod = period();
  const load = async () => {
    controller?.abort();
    const current = new AbortController();
    controller = current;
    const selected = new Set(Array.from(measurements.selectedOptions, option => option.value));
    measurements.replaceChildren();
    measurements.disabled = true;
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
      if (!response.ok) throw new Error("Measurement options unavailable");
      const data = await response.json();
      if (controller !== current) return;
      for (const item of data.options) {
        measurements.add(new Option(item.label, item.value, false, selected.has(item.value)));
      }
      missing.querySelector("span").textContent = data.unmeasured_indicators.join(", ");
      missing.hidden = !data.unmeasured_indicators.length;
      loadedPeriod = period();
      measurements.disabled = false;
      save.disabled = false;
    } catch (failure) {
      if (failure.name !== "AbortError") error.hidden = false;
    } finally {
      if (controller === current) measurements.removeAttribute("aria-busy");
    }
  };
  start.addEventListener("change", load);
  end.addEventListener("change", load);
  reload.addEventListener("click", event => { event.preventDefault(); load(); });
  form.addEventListener("submit", event => {
    if (loadedPeriod !== period() || save.disabled) {
      event.preventDefault();
      load();
    }
  });
})();
