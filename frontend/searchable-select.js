import TomSelect from 'tom-select/base';
import removeButton from 'tom-select/plugins/remove_button/plugin.js';
import checkboxOptions from 'tom-select/plugins/checkbox_options/plugin.js';

TomSelect.define('remove_button', removeButton);
TomSelect.define('checkbox_options', checkboxOptions);

const initialize = (root = document) => {
  // Filter selects are complete native controls before this optional enhancement loads.
  root.querySelectorAll('select[data-filter-multiple]').forEach(select => {
    if (select.dataset.searchable || select.disabled) return;
    const field = document.createElement('div');
    field.dataset.fieldName = select.name;
    select.before(field);
    field.append(select);
    const search = document.createElement('div');
    search.dataset.searchableSearch = '';
    search.dataset.removeLabel = gettext('Remove');
    const query = document.createElement('input');
    query.type = 'search';
    query.id = `${select.id}_search`;
    query.dataset.searchableQuery = '';
    query.setAttribute('aria-label', select.labels?.[0]?.textContent.trim() || select.name);
    search.append(query);
    field.append(search);
    select.dataset.searchable = 'true';
  });
  const selects = Array.from(root.querySelectorAll('select[data-searchable]'));
  if (root.matches?.('select[data-searchable]')) selects.unshift(root);
  for (const select of selects) {
    const field = select.closest('[data-field-name]');
    const search = field?.querySelector('[data-searchable-search]');
    const query = search?.querySelector('[data-searchable-query]');
    if (!query || select.disabled || select.tomselect) continue;
    const origin = search.querySelector('[data-searchable-origin]');
    const empty = search.querySelector('[data-searchable-empty]');
    const emptyText = empty?.textContent.trim() || '—';
    const originKeys = new Map(Array.from(select.options, option => [option.value, option.dataset.originKey]));
    const initial = Array.from(select.options).filter(option => option.defaultSelected).map(option => option.value);
    const placeholder = select.dataset.placeholder || select.querySelector('option[value=""]')?.textContent.trim() || query.labels?.[0]?.textContent.trim();
    query.remove();
    query.classList.remove('ui-input');
    empty?.remove();
    // Reuse the search input as the actual selection control, never a second field in a popup.
    const control = new TomSelect(select, {
      controlInput: query,
      create: false,
      copyClassesToDropdown: false,
      allowEmptyOption: !select.required && !select.multiple,
      placeholder,
      hidePlaceholder: true,
      hideSelected: false,
      refreshThrottle: 0,
      maxOptions: null,
      closeAfterSelect: !select.multiple,
      plugins: select.multiple ? { remove_button: { title: search.dataset.removeLabel }, ...(select.hasAttribute('data-filter-multiple') ? {checkbox_options: {}} : {}) } : {},
      render: {
        no_results() {
          const message = document.createElement('p');
          message.className = 'ui-hint no-results';
          message.dataset.searchableEmpty = '';
          message.setAttribute('role', 'option');
          message.setAttribute('aria-disabled', 'true');
          message.setAttribute('aria-selected', 'false');
          message.textContent = emptyText;
          return message;
        },
      },
    });
    control.control.append(query);
    control.wrapper.classList.remove('ui-select');
    select.setAttribute('aria-hidden', 'true');
    control.wrapper.classList.add('select-picker');
    control.wrapper.dataset.selectPicker = '';
    control.wrapper.id = `${select.id}_picker`;
    field.querySelector('[data-native-select-hint]')?.setAttribute('hidden', '');
    control.dropdown.id = `${select.id}_popup`;
    if (select.multiple) control.dropdown_content.setAttribute('aria-multiselectable', 'true');
    const describedBy = select.getAttribute('aria-describedby');
    if (describedBy) query.setAttribute('aria-describedby', describedBy);
    query.setAttribute('aria-autocomplete', 'list');
    control.inputState();
    const status = document.createElement('span');
    status.className = select.hasAttribute('data-dependent-selection') ? 'ui-hint select-dependency-status' : 'sr-only';
    status.setAttribute('role', 'status');
    if (select.hasAttribute('data-dependent-selection')) control.wrapper.after(status);
    else control.wrapper.append(status);
    if (select.hasAttribute('data-filter-multiple')) {
      // The listbox owns keyboard interaction; check marks are a visual selected state.
      const decorateChecks = () => control.dropdown.querySelectorAll('.tomselect-checkbox').forEach(check => {
        check.disabled = true;
        check.tabIndex = -1;
        check.setAttribute('aria-hidden', 'true');
      });
      control.hook('after', 'refreshOptions', decorateChecks);
      control.on('dropdown_open', decorateChecks);
    }
    control.on('type', text => {
      control.wrapper.classList.toggle('is-searching', Boolean(text));
      queueMicrotask(() => { status.textContent = control.dropdown.querySelector('.no-results') ? emptyText : ''; });
    });
    control.on('dropdown_close', () => {
      control.setTextboxValue('');
      control.wrapper.classList.remove('is-searching');
      status.textContent = '';
    });
    if (origin) {
      // Sifter skips scoring for empty queries; filter results without changing its cached list.
      const searchOptions = control.search.bind(control);
      control.search = term => {
        const results = searchOptions(term);
        if (!origin.value) return results;
        const items = results.items.filter(item => item.id === '' || originKeys.get(item.id) === origin.value);
        return { ...results, items, total: items.length };
      };
      const group = document.createElement('div');
      group.className = 'select-picker-origin';
      group.append(origin.previousElementSibling, origin);
      control.wrapper.after(group);
      origin.addEventListener('change', () => control.refreshOptions(false));
    }
    let syncing = false;
    const sync = () => {
      if (syncing) return;
      const selected = Array.from(select.selectedOptions, option => option.value);
      // Widget changes already update the select. Rebuilding during that same
      // change event detaches the option its keyboard focus still references.
      if (selected.length !== control.items.length || selected.some(value => !control.items.includes(value))) {
        syncing = true;
        control.clearActiveOption();
        control.sync();
        control.refreshOptions(false);
        syncing = false;
      }
      query.setAttribute('aria-invalid', select.getAttribute('aria-invalid') || 'false');
    };
    select.addEventListener('change', sync);
    select.addEventListener('invalid', event => {
      event.preventDefault();
      control.focus();
      query.setAttribute('aria-invalid', 'true');
      query.setCustomValidity(select.validationMessage);
      query.reportValidity();
    });
    control.on('change', () => { query.setCustomValidity(''); query.setAttribute('aria-invalid', 'false'); });
    select.addEventListener('htmx:afterSwap', () => {
      const previous = [...control.items].filter(Boolean);
      // Moving options between single selects changes their selectedness in
      // browsers. Preserve the server's selection before rebuilding the widget.
      const selected = Array.from(select.selectedOptions, option => option.value);
      const updated = select.cloneNode(true);
      control.clear(true);
      control.clearOptions();
      select.replaceChildren(...updated.childNodes);
      select.selectedIndex = -1;
      for (const option of select.options) option.selected = selected.includes(option.value);
      originKeys.clear();
      for (const option of select.options) originKeys.set(option.value, option.dataset.originKey);
      control.sync();
      control.setTextboxValue('');
      status.textContent = select.hasAttribute('data-dependent-selection') && previous.length &&
        previous.some(value => !control.items.includes(value))
        ? gettext('The previous selection is no longer eligible. Choose a person from the updated list.')
        : '';
      control.wrapper.classList.remove('is-searching');
      control.refreshOptions(false);
    });
    select.form?.addEventListener('reset', () => setTimeout(() => {
      control.setValue(initial, true);
      control.setTextboxValue('');
      status.textContent = '';
      query.setCustomValidity('');
      query.removeAttribute('aria-invalid');
      control.close();
    }, 0));
    new MutationObserver(() => {
      control.isRequired = select.required;
      if (select.disabled !== control.isDisabled) select.disabled ? control.disable() : control.enable();
      query.setAttribute('aria-invalid', select.getAttribute('aria-invalid') || 'false');
    }).observe(select, { attributes: true, attributeFilter: ['disabled', 'required', 'aria-invalid'] });
    if (select.getAttribute('aria-invalid')) query.setAttribute('aria-invalid', select.getAttribute('aria-invalid'));
  }
};

initialize();
document.addEventListener('htmx:load', event => initialize(event.detail.elt));
document.addEventListener('htmx:beforeCleanupElement', event => {
  const element = event.detail.elt;
  element.querySelectorAll?.('select').forEach(select => select.tomselect?.destroy());
  if (element.matches?.('select')) element.tomselect?.destroy();
});
