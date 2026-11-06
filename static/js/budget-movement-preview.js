(() => {
  "use strict";
  const preview = document.querySelector("[data-budget-movement-preview]");
  if (!preview) return;
  const form = preview.closest("form");
  const { kind, amount, target } = form.elements;
  const update = () => {
    const direction = preview.dataset[kind.value.toLowerCase()];
    const receiver = kind.value === "TRANSFER" && target.value ? target.selectedOptions[0].textContent : "";
    preview.textContent = [direction, amount.value, receiver].filter(Boolean).join(" · ");
  };
  form.addEventListener("change", update);
  amount.addEventListener("input", update);
  update();
})();
