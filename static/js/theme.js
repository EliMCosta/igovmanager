(() => {
  "use strict";

  // Run in the head before styles render. No storage or inline script is needed.
  const preference = window.matchMedia("(prefers-color-scheme: dark)");
  const applyTheme = () => {
    document.documentElement.dataset.bsTheme = preference.matches ? "dark" : "light";
    document.dispatchEvent(new Event("govtic:theme-change"));
  };
  applyTheme();
  preference.addEventListener("change", applyTheme);
})();
