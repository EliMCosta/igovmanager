(() => {
  'use strict';
  document.querySelectorAll('form[data-ppm-unsaved]').forEach(form => {form.dataset.dirty = 'true';});
  const suggestion = document.getElementById('ppm-date-suggestion');
  if (suggestion) {
    const dates = JSON.parse(suggestion.textContent);
    const fillButton = document.querySelector('[data-ppm-fill-dates]');
    fillButton?.addEventListener('click', () => {
      for (const [field, value] of [['planned_start', dates.start], ['planned_end', dates.end]]) {
        const input = document.getElementById(`id_${field}`);
        if (!input) continue;
        input.value = value;
        input.dispatchEvent(new Event('input', {bubbles:true}));
        input.dispatchEvent(new Event('change', {bubbles:true}));
      }
      const dateStatus = document.querySelector('[data-ppm-date-status]');
      if (dateStatus) dateStatus.textContent = gettext("Dates filled in. Review and save to confirm the change.");
    });
  }
  document.querySelectorAll('[data-ppm-search]').forEach(input => {
    const select = document.getElementById(input.dataset.ppmSearch);
    if (!select) return;
    const allOptions = [...select.options];
    const status = document.createElement('span');
    status.className = 'sr-only';
    status.setAttribute('role', 'status');
    status.setAttribute('aria-live', 'polite');
    input.after(status);
    input.addEventListener('input', () => {
      const locale = window.govticLocale?.language;
      const query = input.value.trim().toLocaleLowerCase(locale);
      const previous = select.value;
      const visible = allOptions.filter(option =>
        !option.value || option.textContent.toLocaleLowerCase(locale).includes(query)
      );
      select.replaceChildren(...visible);
      select.value = visible.some(option => option.value === previous) ? previous : '';
      const count = visible.filter(option => Boolean(option.value)).length;
      status.textContent = typeof interpolate === 'function' && typeof ngettext === 'function'
        ? interpolate(ngettext("%(count)s option available.", "%(count)s options available.", count), { count }, true)
        : String(count);
    });
  });
})();
