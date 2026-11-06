(() => {
  "use strict";

  document.querySelectorAll("[data-evidence-source-fields]").forEach(fields => {
    const source = fields.querySelector('[data-field-name="source"]');
    const alternatives = [...fields.querySelectorAll('[data-field-name="file"], [data-field-name="url"]')];
    if (!source) return;
    const update = () => {
      const chosen = source.querySelector(":checked")?.value;
      // On server validation errors, keep a supplied URL visible even for an older submission.
      if (!chosen && alternatives.some(field => field.querySelector("input").value)) return;
      for (const field of alternatives) {
        field.hidden = chosen !== field.dataset.fieldName;
        field.querySelector("input").disabled = field.hidden;
      }
    };
    source.addEventListener("change", update);
    update();
  });

  const form = document.querySelector("[data-assessment-revision]");
  if (!form) return;
  const dialog = form.querySelector("#assessment-resubmit");
  const editGroups = new Map();
  for (const section of form.querySelectorAll("[data-assessment-edit-group]")) {
    const controls = [...section.querySelectorAll('input:not([type="hidden"]):not([type="search"]), select, textarea')].filter(control => control.name);
    const values = () => JSON.stringify(controls.map(control => {
      if (control.disabled) return null;
      if (control.matches('[type="checkbox"], [type="radio"]')) return control.checked;
      if (control.multiple && control.selectedOptions) return [...control.selectedOptions].map(option => option.value);
      return control.value;
    }));
    editGroups.set(section, { values, initial: values() });
  }
  function showEdits(event) {
    const section = event.target.closest("[data-assessment-edit-group]");
    const edit = editGroups.get(section);
    if (!edit) return;
    document.querySelectorAll(`[data-assessment-dirty="${section.dataset.assessmentEditGroup}"]`).forEach(badge => {
      badge.hidden = edit.initial === edit.values();
    });
  }
  form.addEventListener("input", showEdits);
  form.addEventListener("change", showEdits);
  form.addEventListener("submit", event => {
    if (event.submitter?.value !== "submit" || event.submitter.hasAttribute("data-confirm-resubmit")) return;
    event.preventDefault();
    dialog.showModal();
  });
})();
