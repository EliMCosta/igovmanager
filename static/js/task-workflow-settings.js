(() => {
  const form = document.querySelector('[data-task-workflow]');
  if (!form) return;
  const warn = () => {
    form.querySelector('[data-workflow-warning]').hidden = ![...form.querySelectorAll('tbody tr')].some(row => [...row.querySelectorAll('select')].every(select => select.value === 'deny'));
  };
  form.addEventListener('change', warn);
  form.querySelector('[data-workflow-restore]').addEventListener('click', () => {
    form.querySelectorAll('[data-workflow-default]').forEach(control => {
      if (control.type === 'checkbox') control.checked = control.dataset.workflowDefault === 'true';
      else control.value = control.dataset.workflowDefault;
      control.dispatchEvent(new Event('change', {bubbles: true}));
    });
  });
  warn();
})();
