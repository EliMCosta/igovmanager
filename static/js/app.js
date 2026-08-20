(() => {
  "use strict";

  const sidebar = document.querySelector(".sidebar");
  const toggle = document.querySelector("[data-sidebar-toggle]");

  if (sidebar && toggle) {
    const dismissButtons = document.querySelectorAll("[data-sidebar-dismiss]");
    const mobileViewport = window.matchMedia("(max-width: 991.98px)");

    const setSidebar = (open) => {
      sidebar.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", String(open));
      document.body.classList.toggle("sidebar-open", open && mobileViewport.matches);
      if (open) sidebar.focus();
    };

    toggle.addEventListener("click", () => setSidebar(!sidebar.classList.contains("is-open")));
    dismissButtons.forEach((button) => button.addEventListener("click", () => {
      setSidebar(false);
      toggle.focus();
    }));

    sidebar.querySelectorAll("nav a").forEach((link) => {
      link.addEventListener("click", () => {
        if (mobileViewport.matches) setSidebar(false);
      });
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && sidebar.classList.contains("is-open")) {
        setSidebar(false);
        toggle.focus();
      }
    });

    mobileViewport.addEventListener("change", (event) => {
      if (!event.matches) setSidebar(false);
    });
  }

  document.querySelectorAll("[data-history-back]").forEach((button) => {
    button.addEventListener("click", () => window.history.back());
  });

  document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach((trigger) => {
    new bootstrap.Tooltip(trigger);
  });
})();
