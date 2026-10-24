(() => {
  const level = document.getElementById('id_alignment_level');
  const objective = document.getElementById('id_alignment_objective');
  if (!level || !objective) return;
  const options = Array.from(objective.options).map(option => option.cloneNode(true));
  const goal = document.getElementById('id_goal');
  const goals = goal ? Array.from(goal.options).map(option => option.cloneNode(true)) : [];
  const solution = document.getElementById('id_solution');
  const membership = JSON.parse(solution?.dataset.solutionChoices || '{}');
  const related = ['needs', 'contributing_goals'].map(name => {
    const input = document.getElementById(`id_${name}`);
    return {name, input, options: input ? Array.from(input.options).map(option => option.cloneNode(true)) : []};
  });
  const fitsSolution = (name, value) => !value || !solution?.value || (membership[solution.value]?.[name] || []).includes(value);
  const solutionNote = document.createElement('p');
  solutionNote.className = 'form-text';
  solutionNote.setAttribute('role', 'status');
  solution?.insertAdjacentElement('afterend', solutionNote);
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
    goal.replaceChildren(...goals.filter(option => (!option.value || option.dataset.objective === objective.value) && fitsSolution('goal', option.value)).map(option => option.cloneNode(true)));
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
  const filterSolution = event => {
    const removed = [];
    if (goal?.value && !fitsSolution('goal', goal.value)) removed.push(goal.selectedOptions[0].textContent);
    filterGoals();
    for (const {name, input, options} of related) {
      if (!input) continue;
      const selected = Array.from(input.selectedOptions);
      const values = new Set(selected.map(option => option.value));
      removed.push(...selected.filter(option => !fitsSolution(name, option.value)).map(option => option.textContent));
      input.replaceChildren(...options.filter(option => fitsSolution(name, option.value)).map(option => {
        const copy = option.cloneNode(true);
        copy.selected = values.has(copy.value);
        return copy;
      }));
    }
    solutionNote.textContent = event && removed.length ? solution.dataset.cleared.replace('%(items)s', removed.join('; ')) : '';
  };
  solution?.addEventListener('change', filterSolution);
  filter();
  filterSolution();
})();
