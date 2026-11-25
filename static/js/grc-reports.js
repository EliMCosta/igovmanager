(() => {
  const form = document.getElementById('grc-report-form');
  if (!form) return;
  const input = form.querySelector('[name=columns]');
  const kind = form.querySelector('[name=kind]');
  const container = document.getElementById('report-columns');
  const search = document.getElementById('column-search');
  const risk = JSON.parse(document.getElementById('risk-column-data').textContent);
  const performance = JSON.parse(document.getElementById('performance-column-data').textContent);
  const defaults = JSON.parse(document.getElementById('default-column-data').textContent);
  let selected = input.value.split(',').filter(Boolean);
  function render(focusKey, focusAction) {
    const isRisk = kind.value === "RISKS";
    for (const name of ["filter_status", "filter_unit", "filter_owner"]) {
      const field = form.querySelector(`[name=${name}]`);
      if (!field) continue;
      const wrapper = field.closest('[data-field-name]');
      if (wrapper) wrapper.hidden = !isRisk;
      field.disabled = !isRisk;
      const disclosure = field.closest('details');
      if (disclosure) disclosure.hidden = !isRisk;
    }
    const unit = form.querySelector("[name=unit]");
    if (unit) {
      const unitWrapper = unit.closest('[data-field-name]');
      if (unitWrapper) unitWrapper.hidden = isRisk;
      unit.disabled = isRisk;
    }
    const cadence = form.querySelector("[name=cadence]");
    if (cadence) {
      if (!isRisk) cadence.value = "QUARTERLY";
      [...cadence.options].forEach(option => { option.disabled = !isRisk && option.value !== "QUARTERLY"; });
    }
    const choices = kind.value === 'RISKS' ? risk : performance;
    selected = selected.filter(key => choices.some(([id]) => id === key));
    input.value = selected.join(',');
    const warning = document.getElementById('restricted-column-warning');
    if (warning) warning.hidden = !selected.some(key => warning.dataset.columns.split(',').includes(key));
    container.replaceChildren();
    const ordered = [...selected.map(key => choices.find(([id]) => id === key)), ...choices.filter(([key]) => !selected.includes(key))];
    for (const [key, title] of ordered) {
      if (!title.toLocaleLowerCase().includes(search.value.toLocaleLowerCase())) continue;
      const row = document.createElement('div'); row.className = "flex flex-wrap items-center gap-2 py-2";
      const label = document.createElement('label'); label.className = 'grow';
      const check = document.createElement('input'); check.type = 'checkbox'; check.checked = selected.includes(key); check.className = "ui-choice me-2";
      check.dataset.key = key; check.dataset.action = 'check';
      check.addEventListener('change', () => { selected = check.checked ? [...selected, key] : selected.filter(id => id !== key); render(key, 'check'); });
      label.append(check, document.createTextNode(title)); row.append(label);
      for (const [text, delta] of [[gettext("Move up"), -1], [gettext("Move down"), 1]]) {
        const button = document.createElement('button'); button.type = 'button'; button.className = "ui-button ui-button-small ui-button-secondary"; button.textContent = text;
        button.setAttribute('aria-label', `${text}: ${title}`); button.dataset.key = key; button.dataset.action = text;
        const index = selected.indexOf(key); button.disabled = index < 0 || index + delta < 0 || index + delta >= selected.length;
        button.addEventListener('click', () => { [selected[index], selected[index + delta]] = [selected[index + delta], selected[index]]; render(key, text); });
        row.append(button);
      }
      container.append(row);
    }
    if (focusKey) [...container.querySelectorAll('[data-key]')].find(e => e.dataset.key === focusKey && e.dataset.action === focusAction)?.focus();
  }
  kind.addEventListener('change', () => { selected = kind.value === 'RISKS' ? [...defaults] : performance.map(([key]) => key); render(); });
  document.getElementById('columns-reset').addEventListener('click', () => { selected = kind.value === 'RISKS' ? [...defaults] : performance.map(([key]) => key); render(); });
  search.addEventListener('input', () => render());
  render();
})();
