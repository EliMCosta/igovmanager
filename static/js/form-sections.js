(() => {
  "use strict";

  const controllers = new WeakMap();
  const targetFor = (hash) => {
    try {
      return document.getElementById(decodeURIComponent(hash.slice(1)));
    } catch {
      return null;
    }
  };
  const reveal = (target) => {
    const layout = target?.closest(".form-sections-layout");
    return controllers.get(layout)?.(target);
  };

  const initialize = (root = document) => {
    const navigations = Array.from(root.querySelectorAll("[data-form-sections-nav]"));
    if (root.matches?.("[data-form-sections-nav]")) navigations.unshift(root);
    navigations.forEach((navigation) => {
      if (navigation.dataset.enhanced) return;
      // Embedded task dialogs intentionally use the complete form without a menu.
      if (navigation.closest("[data-project-task-content]")) return;
      const layout = navigation.closest(".form-sections-layout");
      const entries = Array.from(navigation.querySelectorAll('a[href^="#"]'))
        .map((link) => {
          const target = targetFor(link.hash);
          const section = target?.closest(".form-section");
          return section && layout?.contains(section) ? { link, section, target } : null;
        })
        .filter(Boolean);
      if (!entries.length) return;
      navigation.dataset.enhanced = "true";
      layout.dataset.sectionNavigation = "true";
      entries.forEach(({ target }) => { target.tabIndex = -1; });

      const activate = (active) => {
        entries.forEach(({ link, section }) => {
          section.hidden = link !== active.link;
          if (link === active.link) link.setAttribute("aria-current", "location");
          else link.removeAttribute("aria-current");
        });
        if (active.section.tagName === "DETAILS") active.section.open = true;
      };
      const entryFor = (target) => entries.find(({ section }) => target && section.contains(target));
      controllers.set(layout, (target) => {
        const entry = entryFor(target);
        if (!entry) return false;
        activate(entry);
        return true;
      });
      const firstError = entries.find(({ section }) => section.querySelector('[aria-invalid="true"], .is-invalid, .ui-error'));
      activate(firstError || entryFor(targetFor(location.hash)) || entries[0]);

      // Native validation must expose the first invalid control before the browser focuses it.
      let firstInvalid = null;
      layout.closest("form")?.addEventListener("invalid", (event) => {
        const entry = entryFor(event.target);
        if (!entry) return;
        if (firstInvalid) {
          if (event.target !== firstInvalid) event.preventDefault();
          return;
        }
        firstInvalid = event.target;
        activate(entry);
        setTimeout(() => { firstInvalid = null; }, 0);
      }, true);
    });
    // A picker whose options name their units (data-units) lists those of the unit chosen in the field it
    // follows. The selected option stays, never emptied: the server refuses a choice the unit cannot take
    // with a field error, so the person can still pick another.
    root.querySelectorAll("select[data-follows]").forEach((select) => {
      const leader = select.form?.elements[select.dataset.follows];
      if (!leader || select.dataset.followed) return;
      select.dataset.followed = "true";
      const update = () => {
        for (const option of select.options) {
          option.hidden = Boolean(
            option.value
              && leader.value
              && !option.selected
              && !(option.dataset.units || "").split(" ").includes(leader.value),
          );
        }
      };
      leader.addEventListener("change", update);
      select.addEventListener("change", update);
      update();
    });
    // A picker whose options carry consequences (data-option-warnings: {value: text or {text, url, link}})
    // says them when one is chosen, before saving. On load the server already shows the warning.
    root.querySelectorAll("select[data-option-warnings]").forEach((select) => {
      if (select.dataset.warned) return;
      select.dataset.warned = "true";
      const warnings = JSON.parse(select.dataset.optionWarnings);
      const box = document.createElement("p");
      box.className = "ui-alert ui-alert-warning mt-2";
      box.setAttribute("role", "status");
      box.hidden = true;
      select.after(box);
      select.addEventListener("change", () => {
        const warning = warnings[select.value];
        box.replaceChildren();
        box.hidden = !warning;
        if (!warning) return;
        box.append(warning.text || warning);
        if (warning.url) {
          const link = document.createElement("a");
          link.href = warning.url;
          link.textContent = warning.link;
          box.append(" ", link);
        }
      });
    });
  };

  // Reveal before the shared error-summary handler or native anchor navigation focuses the target.
  document.addEventListener("click", (event) => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest('a[href^="#"]');
    if (!link) return;
    const target = targetFor(link.hash);
    if (!reveal(target) || !link.closest("[data-form-sections-nav]")) return;
    event.preventDefault();
    if (location.hash !== link.hash) history.pushState(null, "", link.hash);
    target.focus({ preventScroll: true });
    // Section reflow and a smooth anchor scroll can otherwise move the next menu target mid-click.
    target.scrollIntoView({ block: "nearest", behavior: "instant" });
  }, true);
  window.addEventListener("hashchange", () => {
    const target = targetFor(location.hash);
    if (reveal(target)) target.scrollIntoView({ block: "nearest", behavior: "instant" });
  });

  initialize();
  document.addEventListener("htmx:load", (event) => initialize(event.detail.elt));
})();
