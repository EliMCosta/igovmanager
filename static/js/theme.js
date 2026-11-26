(() => {
  "use strict";

  // Runs in the head before paint. Reads the persisted user choice
  // (light/dark/system) and density, falling back to the OS preference.
  const root = document.documentElement;
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const memory = Object.create(null);
  const fallbackKeys = Object.create(null);

  const stored = (key) => {
    if (fallbackKeys[key]) return memory[key] ?? null;
    try { return window.localStorage.getItem(key); } catch { return memory[key] ?? null; }
  };

  const store = (key, value, fallback) => {
    if (value === fallback) delete memory[key];
    else memory[key] = value;
    try {
      if (value === fallback) window.localStorage.removeItem(key);
      else window.localStorage.setItem(key, value);
      delete fallbackKeys[key];
    } catch { fallbackKeys[key] = true; /* storage unavailable: session-only choice */ }
  };

  // The management shell carries the choices saved on the person's profile; they replace this device's.
  if (root.dataset.themeChoice) store("govtic-theme", root.dataset.themeChoice, "system");
  if (root.dataset.density) store("govtic-density", root.dataset.density, "comfortable");

  const resolveTheme = () => {
    const choice = stored("govtic-theme") || "system";
    return choice === "system" ? (media.matches ? "dark" : "light") : choice;
  };

  const apply = () => {
    const theme = resolveTheme();
    root.dataset.theme = theme;
    root.dataset.themeChoice = stored("govtic-theme") || "system";
    root.dataset.density = stored("govtic-density") || "comfortable";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === "dark" ? "#0f1117" : "#f4f5f7";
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
      store("govtic-theme", choice, "system");
      apply();
      document.dispatchEvent(new Event("govtic:theme-change"));
    },
    setDensity(density) {
      store("govtic-density", density, "comfortable");
      apply();
      document.dispatchEvent(new Event("govtic:theme-change"));
    },
  };
})();
