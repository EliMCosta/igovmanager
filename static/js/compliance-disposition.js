(() => {
  "use strict";
  document.querySelectorAll("[data-disposition-form]").forEach(form => {
    const decision = form.elements.decision;
    const action = form.elements.action;
    const update = () => {
      const keep = decision.value === "KEEP";
      const existing = Boolean(action?.value);
      for (const name of ["title", "description", "owner", "due_date", "action"]) {
        const field = form.querySelector(`[data-field-name="${name}"]`);
        if (!field) continue;
        field.hidden = name === "action" ? keep : keep || existing;
        // Keep values when switching paths. The server ignores fields irrelevant to the decision.
      }
    };
    form.addEventListener("change", update);
    update();
  });
})();
