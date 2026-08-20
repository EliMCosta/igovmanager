(() => {
  "use strict";
  const sidebar = document.querySelector(".sidebar");
  const toggle = document.querySelector("[data-sidebar-toggle]");
  if (sidebar && toggle) {
    toggle.addEventListener("click", () => sidebar.classList.toggle("is-open"));
  }
  document.querySelectorAll("[data-history-back]").forEach((button) => {
    button.addEventListener("click", () => window.history.back());
  });
})();
