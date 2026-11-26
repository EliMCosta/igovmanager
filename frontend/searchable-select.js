import TomSelect from 'tom-select/base';
import removeButton from 'tom-select/plugins/remove_button/plugin.js';
import checkboxOptions from 'tom-select/plugins/checkbox_options/plugin.js';

TomSelect.define('remove_button', removeButton);
TomSelect.define('checkbox_options', checkboxOptions);

const parseOptionUnits = option =>
  (option.dataset.units ?? option.dataset.unit ?? option.dataset.scope ?? '')
    .trim()
    .split(/\s+/)
    .filter(Boolean);
// form-sections.js (deferred) filters plain follower selects with the same rule.
window.govticOptionUnits = parseOptionUnits;
const snapshotSelectOptions = select =>
  Array.from(select.options, (option, index) => ({
    value: option.value,
    text: option.textContent,
    disabled: option.disabled,
    $order: index + 1,
    $option: option,
    unit: option.dataset.unit,
    units: option.dataset.units,
    scope: option.dataset.scope,
    originKey: option.dataset.originKey,
    allowedUnits: parseOptionUnits(option),
  }));

const ensureSearchableWrapper = select => {
  let field = select.closest('[data-field-name], .gov-select-wrap');
  if (!field) {
    field = document.createElement('div');
    field.className = 'gov-select-wrap';
    field.dataset.fieldName = select.name || select.id || 'select';
    select.before(field);
    field.append(select);
  }
  let search = field.querySelector('[data-searchable-search]');
  if (!search) {
    search = document.createElement('div');
    search.dataset.searchableSearch = '';
    search.dataset.removeLabel = typeof gettext === 'function' ? gettext('Remove') : 'Remove';
    const query = document.createElement('input');
    query.type = 'search';
    query.id = `${select.id || select.name || 'select'}_search`;
    query.dataset.searchableQuery = '';
    query.setAttribute(
      'aria-label',
      select.labels?.[0]?.textContent.trim() || select.getAttribute('aria-label') || select.name || select.id || '',
    );
    search.append(query);
    field.append(search);
  }
  return { field, search };
};

const initialize = (root = document) => {
  // Filter selects are complete native controls before this optional enhancement loads.
  root.querySelectorAll('select[data-filter-multiple]').forEach(select => {
    if (select.dataset.searchable || (select.disabled && select.dataset.hidesDisabled !== 'true')) return;
    ensureSearchableWrapper(select);
    select.dataset.searchable = 'true';
  });
  const selects = Array.from(root.querySelectorAll('select[data-searchable]'));
  if (root.matches?.('select[data-searchable]')) selects.unshift(root);
  for (const select of selects) {
    if ((select.disabled && select.dataset.hidesDisabled !== 'true') || select.tomselect) continue;
    const { field, search } = ensureSearchableWrapper(select);
    const query = search?.querySelector('[data-searchable-query]');
    if (!query) continue;
    const origin = search.querySelector('[data-searchable-origin]');
    const empty = search.querySelector('[data-searchable-empty]');
    const emptyText = empty?.textContent.trim() || '—';
    let catalogOptions = snapshotSelectOptions(select);
    const originKeys = new Map(catalogOptions.map(option => [option.value, option.originKey]));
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
    const applyOptionMetadata = () => {
      for (const meta of catalogOptions) {
        if (control.options[meta.value]) Object.assign(control.options[meta.value], meta);
      }
    };
    applyOptionMetadata();
    const baseId = select.id || select.name || 'select';
    control.control.append(query);
    control.wrapper.classList.remove('ui-select');
    select.setAttribute('aria-hidden', 'true');
    control.wrapper.classList.add('select-picker');
    control.wrapper.dataset.selectPicker = '';
    control.wrapper.id = `${baseId}_picker`;
    field.querySelector('[data-native-select-hint]')?.setAttribute('hidden', '');
    control.dropdown.id = `${baseId}_popup`;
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
    // keepSelected: server-rendered values outside the leader's unit stay selected (and visible) until
    // the person changes the leader; the server refuses them with a field error if still invalid.
    const syncFollows = (keepSelected = false) => {
      const leaderName = select.dataset.follows;
      const leader = leaderName ? select.form?.elements[leaderName] : null;
      if (!leader) return;
      const unitValue = leader.value || '';
      const allowEmpty = !select.required && !select.multiple;
      const rawValue = control.getValue();
      const current = (Array.isArray(rawValue) ? rawValue : [rawValue]).filter(Boolean);
      const kept = new Set(keepSelected ? current : []);
      const allowed = catalogOptions.filter(opt =>
        kept.has(opt.value) ||
        (!opt.disabled && (opt.value ? (!unitValue || opt.allowedUnits.includes(unitValue)) : allowEmpty)),
      );
      const allowedValues = new Set(allowed.map(opt => opt.value));
      const validCurrent = current.filter(val => allowedValues.has(val));
      const prevSyncing = syncing;
      syncing = true;
      control.clearActiveOption();
      if (validCurrent.length !== current.length) {
        if (select.multiple) control.setValue(validCurrent, true);
        else control.clear(true);
      }
      control.clearOptions();
      for (const opt of allowed) control.addOption({ ...opt });
      if (validCurrent.length) {
        control.setValue(select.multiple ? validCurrent : validCurrent[0], true);
      }
      for (const option of select.options) {
        const units = parseOptionUnits(option);
        const ok = kept.has(option.value) ||
          (!option.disabled && (!option.value || !unitValue || units.includes(unitValue)));
        option.hidden = !ok;
        if (!ok && option.selected) option.selected = false;
      }
      if (!select.multiple && !validCurrent.length) select.value = '';
      control.refreshOptions(false);
      syncing = prevSyncing;
    };
    if (select.dataset.follows) {
      const leader = select.form?.elements[select.dataset.follows];
      if (leader) {
        const onLeaderChange = () => syncFollows();
        control.syncFollows = syncFollows;
        leader.addEventListener('change', onLeaderChange);
        control.on('destroy', () => leader.removeEventListener('change', onLeaderChange));
        syncFollows(true);
      }
    }
    const sync = () => {
      if (syncing) return;
      const selected = Array.from(select.selectedOptions, option => option.value);
      // Widget changes already update the select. Rebuilding during that same
      // change event detaches the option its keyboard focus still references.
      if (selected.length !== control.items.length || selected.some(value => !control.items.includes(value))) {
        syncing = true;
        control.clearActiveOption();
        control.sync();
        applyOptionMetadata();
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
      catalogOptions = snapshotSelectOptions(select);
      originKeys.clear();
      for (const option of catalogOptions) originKeys.set(option.value, option.originKey);
      control.sync();
      applyOptionMetadata();
      if (select.dataset.follows) syncFollows(true);
      control.setTextboxValue('');
      status.textContent = select.hasAttribute('data-dependent-selection') && previous.length &&
        previous.some(value => !control.items.includes(value))
        ? (typeof gettext === 'function'
          ? gettext('The previous selection is no longer eligible. Choose a person from the updated list.')
          : 'The previous selection is no longer eligible. Choose a person from the updated list.')
        : '';
      control.wrapper.classList.remove('is-searching');
      control.refreshOptions(false);
    });
    select.form?.addEventListener('reset', () => setTimeout(() => {
      control.setValue(initial, true);
      if (select.dataset.follows) syncFollows(true);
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
