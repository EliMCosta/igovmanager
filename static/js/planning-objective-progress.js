(() => {
  "use strict";
  const preview = document.querySelector("[data-objective-progress]");
  if (!preview) return;
  const values = JSON.parse(preview.querySelector("script").textContent);
  const form = preview.closest("form");
  const objective = form.elements.objective_version;
  const progress = form.elements.progress_percent;
  const show = () => {
    const selected = Object.hasOwn(values, objective.value);
    const computed = selected ? values[objective.value] : null;
    const available = computed !== null;
    const reported = progress.value === "" ? NaN : Number(progress.value);
    const difference = available && Number.isFinite(reported) && reported >= 0 && reported <= 100
      ? Math.abs(reported - computed) : null;
    preview.querySelector("[data-progress-choose]").hidden = selected;
    preview.querySelector("[data-progress-available]").hidden = !available;
    preview.querySelector("[data-progress-unavailable]").hidden = !selected || available;
    preview.querySelector("[data-progress-value]").textContent = available ? computed : "";
    preview.querySelector("[data-progress-difference]").hidden = difference === null;
    preview.querySelector("[data-progress-delta]").textContent = difference ?? "";
    preview.querySelector("[data-progress-reason]").hidden = difference === null || difference <= 5;
  };
  objective.addEventListener("change", show);
  progress.addEventListener("input", show);
  show();
})();
