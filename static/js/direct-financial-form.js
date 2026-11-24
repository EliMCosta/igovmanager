(() => {
  const stage = document.querySelector("[data-direct-stage]");
  const submit = document.querySelector("[data-direct-submit]");
  if (!stage || !submit) return;
  const form = submit.closest("form");
  const {entry_type: type, amount, appropriation} = form.elements;
  const summary = form.querySelector("[data-direct-summary]");
  const balance = document.createElement("p");
  balance.id = "direct-available-credit";
  balance.className = "ui-hint";
  balance.setAttribute("role", "status");
  appropriation.after(balance);
  const descriptions = appropriation.getAttribute("aria-describedby");
  appropriation.setAttribute("aria-describedby", [descriptions, balance.id].filter(Boolean).join(" "));
  const balanceLabel = document.querySelector("[data-direct-balance-label]").dataset.directBalanceLabel;
  function update() {
    const stageLabel = type.value ? type.selectedOptions[0].textContent : stage.dataset.placeholder;
    if (stage.textContent !== stageLabel) stage.textContent = stageLabel;
    // A change on blur may run between pointerdown and pointerup on the submit label.
    const submitLabel = submit.dataset[type.value.toLowerCase()] || submit.dataset.save;
    if (submit.textContent !== submitLabel) submit.textContent = submitLabel;
    const credit = appropriation.selectedOptions[0]?.dataset.availableCredit;
    const balanceText = credit ? `${balanceLabel} · ${credit}` : "";
    if (balance.textContent !== balanceText) balance.textContent = balanceText;
    balance.hidden = !credit;
    const parts = [
      type.value && type.selectedOptions[0].textContent,
      window.govticLocale?.moneyInput(amount.value),
      appropriation.value && appropriation.selectedOptions[0].textContent.split(" · ")[0],
    ].filter(Boolean);
    const summaryText = parts.join(" · ");
    if (summary.textContent !== summaryText) summary.textContent = summaryText;
    summary.hidden = parts.length < 2;
  }
  form.addEventListener("change", update);
  amount.addEventListener("input", update);
  update();
})();
