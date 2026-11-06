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
    stage.textContent = type.value ? type.selectedOptions[0].textContent : stage.dataset.placeholder;
    submit.textContent = submit.dataset[type.value.toLowerCase()] || submit.dataset.save;
    const credit = appropriation.selectedOptions[0]?.dataset.availableCredit;
    const balanceText = credit ? `${balanceLabel} · ${credit}` : "";
    if (balance.textContent !== balanceText) balance.textContent = balanceText;
    balance.hidden = !credit;
    const parts = [
      type.value && type.selectedOptions[0].textContent,
      window.govticLocale?.moneyInput(amount.value),
      appropriation.value && appropriation.selectedOptions[0].textContent.split(" · ")[0],
    ].filter(Boolean);
    summary.textContent = parts.join(" · ");
    summary.hidden = parts.length < 2;
  }
  form.addEventListener("change", update);
  amount.addEventListener("input", update);
  update();
})();
