(() => {
  const form = document.querySelector("[data-module-settings]");
  if (!form) return;
  const inputs = Array.from(form.querySelectorAll("[data-module-key]"));
  const byKey = new Map(inputs.map((input) => [input.value, input]));
  // Disabled checkboxes are not submitted by browsers. Their hidden companions
  // preserve each child's own selection independently of ancestor availability.
  const preserved = new Map(inputs.map((input) => {
    const hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = input.name;
    hidden.value = input.value;
    hidden.disabled = true;
    input.after(hidden);
    return [input.value, hidden];
  }));
  function refresh() {
    for (const input of inputs) {
      const ancestors = input.dataset.moduleAncestors.split(" ").filter(Boolean);
      input.disabled = ancestors.some((key) => !byKey.get(key).checked);
      preserved.get(input.value).disabled = !(input.disabled && input.checked);
    }
  }
  form.addEventListener("change", refresh);
  const enableAll = form.querySelector("[data-enable-all-modules]");
  enableAll.hidden = false;
  enableAll.addEventListener("click", () => {
    for (const input of inputs) input.checked = true;
    refresh();
  });
  refresh();
})();
