(() => {
  const selector = document.querySelector('[data-analysis-selector]');
  const form = selector?.querySelector('[data-analysis-form]');
  if (!form) return;
  form.removeAttribute('target');
  const unit = form.elements.scope_unit;
  const mode = form.elements.scope_mode;
  const inactive = form.elements.scope_inactive;
  const searchBox = form.querySelector('[data-scope-search]');
  const search = searchBox.querySelector('input');
  const options = Array.from(unit.options);
  searchBox.hidden = false;
  const refresh = () => {
    const term = search.value.trim().toLocaleLowerCase();
    const selected = unit.value;
    unit.replaceChildren(...options.filter(option => option.value === selected || option.value === 'all' ||
      ((inactive.checked || option.dataset.active === 'true') && option.textContent.toLocaleLowerCase().includes(term))));
    for (const option of unit.options) option.hidden = false;
    unit.value = selected;
  };
  const coverage = () => {
    const meaningful = unit.value !== 'all' && unit.selectedOptions[0]?.dataset.children === 'true';
    mode.hidden = !meaningful;
    form.querySelector('label[for="analysis-mode"]').hidden = !meaningful;
    if (!meaningful) mode.value = 'subtree';
  };
  search.addEventListener('input', refresh);
  inactive.addEventListener('change', refresh);
  unit.addEventListener('change', coverage);
  refresh(); coverage();
  const dirty = new Set();
  document.querySelectorAll('form[method="post"]:not([data-analysis-form])').forEach(other => {
    other.addEventListener('input', () => dirty.add(other));
    other.addEventListener('change', () => dirty.add(other));
    other.addEventListener('submit', () => dirty.delete(other));
  });
  form.addEventListener('submit', event => {
    if (dirty.size && !window.confirm(gettext('Changing the analysis scope will leave this form. Discard unsaved changes?'))) {
      event.preventDefault();
    }
  });
  const close = () => { selector.open = false; };
  const closeOutside = event => {
    if (selector.open && !selector.contains(event.target)) close();
  };
  document.addEventListener('click', closeOutside);
  document.addEventListener('focusin', closeOutside);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && selector.open) {
      close();
      selector.querySelector('summary').focus();
    }
  });
})();
