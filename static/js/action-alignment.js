(() => {
  const level = document.getElementById('id_alignment_level');
  const objective = document.getElementById('id_alignment_objective');
  if (!level || !objective) return;
  const options = Array.from(objective.options).map(option => option.cloneNode(true));
  const goal = document.getElementById('id_goal');
  const goals = goal ? Array.from(goal.options).map(option => option.cloneNode(true)) : [];
  const filterGoals = () => {
    if (!goal) return;
    const selected = goal.value;
    goal.replaceChildren(...goals.filter(option => !option.value || option.dataset.objective === objective.value).map(option => option.cloneNode(true)));
    goal.value = Array.from(goal.options).some(option => option.value === selected) ? selected : '';
  };
  objective.addEventListener('change', filterGoals);
  const filter = () => {
    const selected = objective.value;
    objective.replaceChildren(...options.filter(option => !option.value || option.value.startsWith(`${level.value}:`)).map(option => option.cloneNode(true)));
    objective.value = Array.from(objective.options).some(option => option.value === selected) ? selected : '';
    filterGoals();
  };
  level.addEventListener('change', filter);
  filter();
})();
