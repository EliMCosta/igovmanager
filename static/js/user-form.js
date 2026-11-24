(() => {
  "use strict";

  const togglePasswordFields = (select) => {
    const form = select.form;
    if (!form) return;
    const isLocal = select.value === "LOCAL";
    for (const name of ["password", "password_confirm"]) {
      const box = form.querySelector(`[data-field-name="${name}"]`);
      if (!box) continue;
      const hasError = Boolean(box.querySelector(".ui-error"));
      box.hidden = !isLocal && !hasError;
      if (!isLocal && !hasError) {
        const input = box.querySelector("input");
        if (input) input.value = "";
      }
    }
  };

  const initialize = (root = document) => {
    root.querySelectorAll("select[data-account-type]").forEach((select) => {
      if (select.dataset.accountTypeBound) return;
      select.dataset.accountTypeBound = "true";
      select.addEventListener("change", () => togglePasswordFields(select));
      togglePasswordFields(select);
    });
  };

  initialize();
  document.addEventListener("htmx:load", (event) => initialize(event.detail.elt));
})();
