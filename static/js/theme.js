(() => {
  "use strict";

  // Runs in the head before paint. Reads the persisted user choice
  // (light/dark/system) and density, falling back to the OS preference.
  const root = document.documentElement;
  const media = window.matchMedia("(prefers-color-scheme: dark)");

  const stored = (key) => {
    try { return window.localStorage.getItem(key); } catch { return null; }
  };

  const resolveTheme = () => {
    const choice = stored("govtic-theme") || "system";
    return choice === "system" ? (media.matches ? "dark" : "light") : choice;
  };

  const apply = () => {
    root.dataset.theme = resolveTheme();
    root.dataset.themeChoice = stored("govtic-theme") || "system";
    root.dataset.density = stored("govtic-density") || "comfortable";
  };

  apply();

  media.addEventListener("change", () => {
    if ((stored("govtic-theme") || "system") === "system") {
      apply();
      document.dispatchEvent(new Event("govtic:theme-change"));
    }
  });

  // Public API used by the preferences menu.
  window.govticTheme = {
    setTheme(choice) {
      try {
        if (choice === "system") window.localStorage.removeItem("govtic-theme");
        else window.localStorage.setItem("govtic-theme", choice);
      } catch { /* storage unavailable: session-only theme */ }
      apply();
      document.dispatchEvent(new Event("govtic:theme-change"));
    },
    setDensity(density) {
      try {
        if (density === "comfortable") window.localStorage.removeItem("govtic-density");
        else window.localStorage.setItem("govtic-density", density);
      } catch { /* storage unavailable */ }
      apply();
      document.dispatchEvent(new Event("govtic:theme-change"));
    },
  };
})();
