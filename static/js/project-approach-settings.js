(() => {
  "use strict";
  document.querySelectorAll('select[name="approach"]').forEach((approach) => {
    approach.addEventListener("change", () => {
      const agile = approach.value === "SCRUM";
      const form = approach.form;
      if (!form) return;
      if (form.elements.gantt_enabled) form.elements.gantt_enabled.checked = !agile;
      if (form.elements.kanban_enabled) form.elements.kanban_enabled.checked = agile;
      if (form.elements.default_scheduling_mode) form.elements.default_scheduling_mode.value = agile ? "MANUAL" : "AUTO";
    });
  });
})();
