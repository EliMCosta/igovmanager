(() => {
  const form = document.querySelector("[data-baseline-schedule]");
  if (!form) return;
  const counts = JSON.parse(document.getElementById("baseline-schedule-counts").textContent);
  const domains = [...form.querySelectorAll("[name=domains]")];
  const preview = form.querySelector("[data-schedule-preview]");
  const countLine = form.querySelector("[data-schedule-count]");
  const dates = form.querySelector("[data-schedule-dates]");
  const {first_due: firstDue, spread_days: spread, only_unscheduled: onlyUnscheduled} = form.elements;
  const formatter = new Intl.DateTimeFormat(document.documentElement.lang, {
    dateStyle: "medium", timeZone: "UTC",
  });
  function update() {
    const index = onlyUnscheduled.checked ? 1 : 0;
    const selected = domains.filter(input => input.checked);
    for (const input of domains) {
      input.labels[0].querySelector("[data-domain-schedule-count]").textContent =
        `(${counts[input.value]?.[index] || 0})`;
    }
    const eligible = selected.length ? selected : domains;
    const total = eligible.reduce((sum, input) => sum + (counts[input.value]?.[index] || 0), 0);
    countLine.textContent = countLine.dataset.template.replace("%(count)s", total);
    const first = new Date(firstDue.value + "T00:00:00Z");
    const days = spread.valueAsNumber;
    dates.textContent = "";
    if (total && Number.isFinite(first.getTime()) && spread.validity.valid && Number.isInteger(days)) {
      // Use the same integer spacing as schedule_baseline_controls.
      const last = new Date(first);
      last.setUTCDate(first.getUTCDate() + Math.floor((total - 1) * days / total));
      dates.textContent = formatter.formatRange(first, last);
    }
  }
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  update();
  preview.hidden = false;
})();
