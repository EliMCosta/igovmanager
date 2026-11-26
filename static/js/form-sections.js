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

      const form = layout.closest("form");
      const fieldValue = (control) => {
        if (!control) return "";
        if (control instanceof HTMLSelectElement) {
          return [...control.selectedOptions].filter(option => option.value).map(option => option.label).join(", ");
        }
        return control.value.trim();
      };
      const summaries = navigation.querySelectorAll("[data-field-summary]");
      const updateSummaries = () => summaries.forEach(summary => {
        summary.textContent = `${summary.dataset.label} · ${fieldValue(document.getElementById(summary.dataset.fieldSummary)) || "—"}`;
      });
      if (summaries.length) {
        form.addEventListener("input", updateSummaries);
        form.addEventListener("change", updateSummaries);
        updateSummaries();
      }
      if (form?.hasAttribute("data-review-form-progress")) {
        const dialog = form.querySelector("#form-review-dialog");
        const content = dialog.querySelector("[data-form-review-content]");
        const sections = entries.map(({ link, section }) => ({
          title: link.querySelector("[data-form-section-title]").textContent,
          badge: link.querySelector("[data-form-section-status]"),
          fields: [...section.querySelectorAll("label[for]")]
            .map(label => ({ label, control: label.control }))
            .filter(({ control }) => control?.name && !control.disabled),
        }));
        const updateStatus = () => sections.forEach(({ badge, fields }) => {
          const filled = fields.filter(({ control }) => fieldValue(control)).length;
          const missing = fields.filter(({ control }) => control.required && !fieldValue(control)).length;
          badge.textContent = missing
            ? interpolate(ngettext("%s required field missing", "%s required fields missing", missing), [missing])
            : interpolate(gettext("%s of %s fields filled"), [filled, fields.length]);
          badge.hidden = false;
        });
        updateStatus();
        form.addEventListener("input", updateStatus);
        form.addEventListener("change", updateStatus);
        form.addEventListener("submit", event => {
          if (dialog.open && event.submitter?.hasAttribute("data-form-confirm-save")) return;
          event.preventDefault();
          content.replaceChildren(...sections.map(({ title, fields }) => {
            const section = document.createElement("section");
            const heading = document.createElement("h3");
            heading.textContent = title;
            const list = document.createElement("dl");
            list.className = "detail-grid detail-grid-compact";
            for (const { label, control } of fields) {
              const cell = document.createElement("div");
              const term = document.createElement("dt");
              const value = document.createElement("dd");
              term.textContent = label.textContent.trim();
              value.textContent = fieldValue(control) || "—";
              value.className = "detail-prose preline";
              cell.append(term, value);
              list.append(cell);
            }
            section.append(heading, list);
            return section;
          }));
          dialog.showModal();
        });
      }

      // Native validation must expose the first invalid control before the browser focuses it.
      let firstInvalid = null;
      form?.addEventListener("invalid", (event) => {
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
    // A picker whose options name their units (data-units / data-unit / data-scope) lists those of the unit
    // chosen in the field it follows and clears selections that no longer belong to that unit.
    const optionUnits = window.govticOptionUnits; // searchable-select.js, loaded before this deferred script
    root.querySelectorAll("select[data-follows]").forEach((select) => {
      const leader = select.form?.elements[select.dataset.follows];
      if (!leader || select.dataset.followed) return;
      select.dataset.followed = "true";
      // keepSelected (page load): a saved value outside the leader's unit stays until the leader changes.
      const update = (keepSelected = false) => {
        if (select.tomselect?.syncFollows) {
          select.tomselect.syncFollows(keepSelected);
          return;
        }
        let clearedInvalid = false;
        for (const option of select.options) {
          const allowed = (keepSelected && option.selected) || (!option.disabled && (
            !option.value
            || !leader.value
            || optionUnits(option).includes(leader.value)
          ));
          option.hidden = !allowed;
          if (!allowed && option.selected) {
            option.selected = false;
            clearedInvalid = true;
          }
        }
        if (clearedInvalid && !select.multiple && !Array.from(select.selectedOptions).some((opt) => !opt.hidden && !opt.disabled)) {
          select.value = "";
        }
      };
      leader.addEventListener("change", () => update());
      select.addEventListener("change", () => {
        if (!select.tomselect?.syncFollows) update(true);
      });
      update(true);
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
