(() => {
  const form = document.querySelector("[data-campaign-assignments]");
  if (!form) return;

  const choices = form.querySelectorAll("select[data-assignment-role]");
  form.addEventListener("formdata", ({ formData }) => {
    const assignments = { executor: {}, reviewer: {} };
    for (const choice of choices) {
      if (choice.value) {
        assignments[choice.dataset.assignmentRole][choice.dataset.controlId] = choice.value;
      }
    }
    formData.set("control_assignments", JSON.stringify(assignments));
  });
  for (const choice of choices) choice.disabled = false;
})();
