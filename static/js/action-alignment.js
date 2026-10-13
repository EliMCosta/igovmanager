(() => {
  const level = document.getElementById('id_alignment_level');
  const objective = document.getElementById('id_alignment_objective');
  if (!level || !objective) return;
  const options = Array.from(objective.options).map(option => option.cloneNode(true));
  const goal = document.getElementById('id_goal');
  const goals = goal ? Array.from(goal.options).map(option => option.cloneNode(true)) : [];
  // Says what a level change cleared instead of clearing it silently (R12-PLAN-01).
  const note = document.createElement('p');
  note.className = 'form-text text-warning-emphasis';
  note.setAttribute('role', 'status');
  note.id = 'alignment-level-note';
  level.setAttribute('aria-describedby', note.id);
  objective.insertAdjacentElement('afterend', note);
  const filterGoals = () => {
    if (!goal) return;
    const selected = goal.value;
    goal.replaceChildren(...goals.filter(option => !option.value || option.dataset.objective === objective.value).map(option => option.cloneNode(true)));
    goal.value = Array.from(goal.options).some(option => option.value === selected) ? selected : '';
  };
  objective.addEventListener('change', () => {
    note.textContent = '';
    filterGoals();
  });
  const filter = event => {
    const selected = objective.value;
    const chosenGoal = goal ? goal.value : '';
    objective.replaceChildren(...options.filter(option => !option.value || option.value.startsWith(`${level.value}:`)).map(option => option.cloneNode(true)));
    objective.value = Array.from(objective.options).some(option => option.value === selected) ? selected : '';
    filterGoals();
    const cleared = (selected && !objective.value) || (chosenGoal && goal && !goal.value);
    note.textContent = event && cleared ? level.dataset.cleared || '' : '';
  };
  level.addEventListener('change', filter);
  filter();
})();
