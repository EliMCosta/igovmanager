(() => {
  'use strict';
  document.querySelectorAll('form[data-ppm-unsaved]').forEach(form => {form.dataset.dirty = 'true';});
  const suggestion = document.getElementById('ppm-date-suggestion');
  if (suggestion) {
    const dates = JSON.parse(suggestion.textContent);
    document.querySelector('[data-ppm-fill-dates]').addEventListener('click', () => {
      for (const [field, value] of [['planned_start', dates.start], ['planned_end', dates.end]]) {
        const input = document.getElementById(`id_${field}`);
        input.value = value;
        input.dispatchEvent(new Event('input', {bubbles:true}));
        input.dispatchEvent(new Event('change', {bubbles:true}));
      }
      document.querySelector('[data-ppm-date-status]').textContent = 'Datas preenchidas. Revise e salve para confirmar a alteração.';
    });
  }
  document.querySelectorAll('[data-ppm-search]').forEach(input => {
    const select = document.getElementById(input.dataset.ppmSearch);
    input.addEventListener('input', () => {
      const query = input.value.trim().toLocaleLowerCase('pt-BR');
      for (const option of select.options) {
        option.hidden = !!option.value && !option.textContent.toLocaleLowerCase('pt-BR').includes(query);
        option.disabled = option.hidden;
      }
      if (select.selectedOptions[0]?.hidden) select.value = '';
    });
  });
  const group = document.querySelector('[data-ppm-group-status]');
  if (group) group.querySelector('form').addEventListener('submit', event => {
    const status = document.getElementById('id_status');
    if (status.value !== group.dataset.ppmGroupStatus && ['COMPLETED', 'CANCELLED'].includes(status.value)) {
      const title = document.getElementById('id_title').value;
      if (!window.confirm(`Confirmar a situação ${status.selectedOptions[0].textContent} para ${title}?`)) {event.preventDefault(); event.stopPropagation();}
    }
  });
})();
