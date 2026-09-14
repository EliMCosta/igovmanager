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
    editor.addEventListener('change', () => sync(true));
    sync();
  });
})();
