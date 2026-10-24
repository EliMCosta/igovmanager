(() => {
  const target = document.getElementById('id_target_kind');
  const level = document.getElementById('id_management_level');
  const unit = document.getElementById('id_unit');
  if (!target || !level || !unit) return;
  const form = target.form;
  const note = document.createElement('p');
  note.className = 'form-text';
  note.setAttribute('role', 'status');
  note.id = 'indicator-scope-note';
  target.insertAdjacentElement('afterend', note);
  const levelNote = document.createElement('p');
  levelNote.className = 'form-text';
  levelNote.setAttribute('role', 'status');
  level.insertAdjacentElement('afterend', levelNote);
  const kinds = Array.from(target.options).map(option => option.value).filter(Boolean);
  const update = (event) => {
    const institutional = target.querySelector('option[value="institutional_objective"]');
    institutional.disabled = level.value !== 'STRATEGIC';
    levelNote.textContent = institutional.disabled ? target.dataset.levelMessage : '';
    if (institutional.disabled && target.value === 'institutional_objective' && event?.target === level) {
      target.value = '';
      target.dispatchEvent(new Event('change', {bubbles: true}));
      return;
    }
    for (const name of kinds) {
      const input = form.elements[name];
      if (input) input.required = name === target.value;
    }
    unit.required = Boolean(target.value && !['objective', 'institutional_objective'].includes(target.value));
    const selected = form.elements[target.value]?.selectedOptions?.[0];
    const unitId = selected?.dataset.unitId;
    const unitOption = Array.from(unit.options).find(option => option.value && option.value === unitId);
    note.textContent = unitOption ? target.dataset.unitMessage.replace('%(unit)s', unitOption.textContent) : '';
    // Only suggest an authorized unit into an empty field. An explicit different unit is never overwritten.
    if (unitOption && !unit.value && event && event.target !== unit) {
      if (unit.tomselect) unit.tomselect.setValue(unitId);
      else {
        unit.value = unitId;
        unit.dispatchEvent(new Event('change', {bubbles: true}));
      }
    }
  };
  form.addEventListener('change', update);
  update();
})();
