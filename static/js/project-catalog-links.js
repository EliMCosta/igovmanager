(() => {
  'use strict';
  document.querySelectorAll('[data-project-catalog-links]').forEach(editor => {
    if (editor.dataset.initialized) return;
    editor.dataset.initialized = 'true';
    const form = editor.closest('form');
    const sync = (clear = false) => {
      let visible = 0;
      editor.querySelectorAll('[data-catalog-item]').forEach(item => {
        const select = form.elements.namedItem(item.dataset.catalogKind);
        const selected = [...(select?.selectedOptions || [])].some(option => option.value === item.dataset.catalogItem);
        item.hidden = !selected;
        if (selected) visible += 1;
        item.querySelectorAll('[data-catalog-version]').forEach(row => {
          const version = row.querySelector('[data-version-toggle]');
          if (!selected && clear) version.checked = false;
          version.disabled = !selected;
          const releases = row.querySelector('[data-version-releases]');
          releases.hidden = !version.checked;
          releases.disabled = !selected || !version.checked;
          if (clear && (!selected || !version.checked)) {
            releases.querySelectorAll('input').forEach(input => { input.checked = false; });
          }
        });
      });
      editor.querySelector('[data-catalog-empty]').hidden = visible > 0;
    };
    form.addEventListener('change', event => {
      if (['products', 'services'].includes(event.target.name) || editor.contains(event.target)) sync(true);
    });
    sync();
  });
})();
