(() => {
  "use strict";
  const preview = document.querySelector("[data-assignment-preview]");
  if (!preview) return;
  const form = preview.closest("form");
  const description = form.querySelector("[data-assignment-role-description]");
  const { user, role, scope, unit } = form.elements;
  const update = () => {
    const target = scope.value === "UNIT" ? unit : scope;
    const fields = [user, role, target];
    preview.textContent = fields.every(field => field.value)
      ? fields.map(field => field.selectedOptions[0].textContent.trim()).join(" · ")
      : preview.dataset.placeholder;
    description.textContent = role.selectedOptions[0]?.dataset.roleDescription || "";
    description.hidden = !description.textContent;
  };
  form.addEventListener("change", update);
  update();
})();
