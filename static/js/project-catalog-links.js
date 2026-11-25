(() => {
  'use strict';
  document.querySelectorAll('[data-project-catalog-links]').forEach(editor => {
    if (editor.dataset.initialized) return;
    editor.dataset.initialized = 'true';
    const sync = (clear = false) => {
      editor.querySelectorAll('[data-catalog-version]').forEach(row => {
        const version = row.querySelector('[data-version-toggle]');
        const releases = row.querySelector('[data-version-releases]');
        releases.hidden = !version.checked;
        releases.disabled = !version.checked;
        if (clear && !version.checked) {
          releases.querySelectorAll('input').forEach(input => { input.checked = false; });
        }
      });
    };
    editor.addEventListener('change', event => {
      const target = event.target;
      const item = target && target.closest('[data-catalog-item]');
      if (item) {
        if (target.matches('[data-version-toggle]') && target.checked) {
          const itemBox = item.querySelector('[data-item-only]');
          if (itemBox) itemBox.checked = true;
        } else if (target.matches('[data-item-only]') && !target.checked) {
          item.querySelectorAll('[data-version-toggle]').forEach(version => {
            version.checked = false;
          });
          item.querySelectorAll('[data-version-releases] input').forEach(input => {
            input.checked = false;
          });
        }
      }
      sync(true);
    });
    sync();
  });
})();
