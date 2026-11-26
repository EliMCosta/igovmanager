(() => {
  const form = document.querySelector("[data-module-settings]");
  if (!form) return;
  const editable = !form.hasAttribute("data-module-read-only");
  const inputs = [...form.querySelectorAll("[data-module-key]")];
  const byKey = new Map(inputs.map(input => [input.value, input]));
  const ancestors = input => input.dataset.moduleAncestors.split(" ").filter(Boolean).map(key => byKey.get(key));
  const wasEnabled = input => [input, ...ancestors(input)].every(item => item.dataset.saved === "true");
  const isEnabled = input => input.checked && ancestors(input).every(item => item.checked);
  const preserved = new Map();
  if (editable) {
    for (const input of inputs) {
      const hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = input.name;
      hidden.value = input.value;
      input.after(hidden);
      preserved.set(input, hidden);
    }
  }
  const sections = [...form.querySelectorAll("[data-module-section-count]")];
  const summary = form.querySelector("[data-module-count]");
  function refresh() {
    for (const input of inputs) {
      const unavailable = ancestors(input).some(parent => !parent.checked);
      input.disabled = !editable || unavailable;
      if (editable) preserved.get(input).disabled = !(unavailable && input.checked);
      const partial = input.parentElement.querySelector("[data-module-partial]");
      if (partial) {
        const descendants = inputs.filter(child => ancestors(child).includes(input));
        const mixed = isEnabled(input) && descendants.some(child => !isEnabled(child));
        input.indeterminate = mixed;
        partial.hidden = !mixed;
      }
    }
    for (const count of sections) {
      const choices = [...count.closest("details").querySelectorAll("[data-module-key]")];
      count.textContent = `${choices.filter(isEnabled).length}/${choices.length}`;
    }
    if (!editable) return false;
    const enabled = inputs.filter(input => isEnabled(input) && !wasEnabled(input));
    const disabled = inputs.filter(input => !isEnabled(input) && wasEnabled(input));
    summary.textContent = summary.dataset.summary.replace("%(enabled)s", enabled.length)
      .replace("%(disabled)s", disabled.length);
    for (const [state, changed] of [["enabled", enabled], ["disabled", disabled]]) {
      form.querySelector(`[data-module-${state}-wrap]`).hidden = !changed.length;
      form.querySelector(`[data-module-${state}]`).replaceChildren(...changed.map(input => {
        const row = document.createElement("li");
        row.textContent = [...ancestors(input), input].map(item => item.labels[0].textContent).join(" / ");
        return row;
      }));
    }
    form.querySelector("[data-module-list]").hidden = !enabled.length && !disabled.length;
    return Boolean(enabled.length || disabled.length);
  }
  form.addEventListener("change", refresh);
  if (editable) {
    form.querySelector("[data-module-changes]").hidden = false;
    const enableAll = form.querySelector("[data-enable-all-modules]");
    enableAll.hidden = false;
    enableAll.addEventListener("click", () => {
      for (const input of inputs) input.checked = true;
      refresh();
    });
    const dialog = form.querySelector("#module-changes-dialog");
    form.addEventListener("submit", event => {
      if ((dialog.open && event.submitter?.hasAttribute("data-module-confirm")) || !refresh()) return;
      event.preventDefault();
      dialog.querySelector("[data-module-confirm-count]").textContent = summary.textContent;
      dialog.showModal();
    });
  }
  refresh();
})();
