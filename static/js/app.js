(() => {
  "use strict";

  const sidebar = document.querySelector(".sidebar");
  const toggle = document.querySelector("[data-sidebar-toggle]");

  if (sidebar && toggle) {
    const dismissButtons = document.querySelectorAll("[data-sidebar-dismiss]");
    const mobileViewport = window.matchMedia("(max-width: 991.98px)");
    const currentLink = sidebar.querySelector('nav a[aria-current="page"]');

    const revealCurrentLink = () => {
      if (!currentLink) return;
      const sidebarRect = sidebar.getBoundingClientRect();
      const linkRect = currentLink.getBoundingClientRect();
      if (linkRect.top < sidebarRect.top || linkRect.bottom > sidebarRect.bottom) {
        sidebar.scrollTop += linkRect.top
          - sidebarRect.top
          - ((sidebar.clientHeight - linkRect.height) / 2);
      }
    };

    const setSidebar = (open) => {
      sidebar.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", String(open));
      document.body.classList.toggle("sidebar-open", open && mobileViewport.matches);
      if (open) {
        sidebar.focus({ preventScroll: true });
        revealCurrentLink();
      }
    };

    requestAnimationFrame(revealCurrentLink);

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

  document.addEventListener("submit", (event) => {
    const submitter = event.submitter;
    const confirmation = submitter?.dataset.confirm;
    if (confirmation && !window.confirm(confirmation)) {
      event.preventDefault();
      return;
    }
    if (event.target.matches("[data-track-unsaved], .form-track-unsaved")) {
      event.target.dataset.submitted = "true";
    }
  });

  const trackedForms = document.querySelectorAll(
    "form[data-track-unsaved], form.form-track-unsaved",
  );
  trackedForms.forEach((form) => {
    const indicator = form.querySelector("[data-unsaved-indicator]");
    const markDirty = () => {
      form.dataset.dirty = "true";
      if (indicator) indicator.hidden = false;
    };
    form.addEventListener("input", markDirty);
    form.addEventListener("change", markDirty);
  });

  window.addEventListener("beforeunload", (event) => {
    const dirty = Array.from(trackedForms).some(
      (form) => form.dataset.dirty === "true" && form.dataset.submitted !== "true",
    );
    if (dirty) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  const errorSummary = document.querySelector("[data-error-summary]");
  if (errorSummary) errorSummary.focus();

  const resetControlOption = (picker, id) => {
    const option = Array.from(picker?.querySelectorAll("[data-control-option]") || [])
      .find((candidate) => candidate.dataset.controlId === id);
    if (!option) return;
    option.disabled = false;
    option.classList.remove("is-selected");
    option.querySelector(".control-option-action").textContent = "Adicionar";
  };

  document.addEventListener("click", (event) => {
    const remove = event.target.closest("[data-control-remove]");
    if (remove) {
      const chip = remove.closest("[data-control-chip]");
      const picker = remove.closest("[data-control-picker]");
      const id = chip?.dataset.controlChip;
      chip?.remove();
      resetControlOption(picker, id);
      if (picker && !picker.querySelector("[data-control-chip]")) {
        picker.querySelector("[data-control-selected]").insertAdjacentHTML(
          "beforeend",
          '<p class="control-picker-empty" data-control-empty>Nenhum controle selecionado.</p>',
        );
      }
      return;
    }

    const option = event.target.closest("[data-control-option]");
    if (!option || option.disabled) return;
    const picker = option.closest("[data-control-picker]");
    if (!picker) return;
    if (picker.dataset.multiple === "false") {
      picker.querySelectorAll("[data-control-chip]").forEach((chip) => {
        resetControlOption(picker, chip.dataset.controlChip);
        chip.remove();
      });
    }
    picker.querySelector("[data-control-empty]")?.remove();
    const label = document.createElement("label");
    label.className = "control-chip";
    label.dataset.controlChip = option.dataset.controlId;
    const checkbox = document.createElement("input");
    checkbox.type = picker.dataset.multiple === "false" ? "radio" : "checkbox";
    checkbox.name = picker.dataset.fieldName;
    checkbox.value = option.dataset.controlId;
    checkbox.checked = true;
    const copy = document.createElement("span");
    const strong = document.createElement("strong");
    strong.textContent = option.dataset.controlCode;
    copy.append(strong, document.createTextNode(` — ${option.dataset.controlTitle}`));
    const small = document.createElement("small");
    small.textContent = option.dataset.controlDomain;
    copy.appendChild(small);
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.controlRemove = "";
    button.setAttribute("aria-label", `Remover ${option.dataset.controlCode}`);
    button.textContent = "×";
    label.append(checkbox, copy, button);
    picker.querySelector("[data-control-selected]").appendChild(label);
    option.disabled = true;
    option.classList.add("is-selected");
    option.querySelector(".control-option-action").textContent = "Selecionado";
  });

  document.addEventListener("change", (event) => {
    if (!event.target.matches("[data-control-catalog]")) return;
    const picker = event.target.form?.querySelector("[data-control-picker]");
    const selected = picker?.querySelector("[data-control-selected]");
    if (!selected) return;
    selected.replaceChildren();
    selected.insertAdjacentHTML(
      "beforeend",
      '<p class="control-picker-empty" data-control-empty>Nenhum controle selecionado.</p>',
    );
  });

  document.querySelectorAll("[data-glpi-form]").forEach((form) => {
    const version = form.querySelector("[data-glpi-version]");
    if (!version) return;
    const updateCredentials = () => {
      form.dataset.version = version.value;
      const legacy = new Set(["app_token", "user_token"]);
      const modern = new Set([
        "api_version",
        "client_id",
        "client_secret",
        "oauth_username",
        "oauth_password",
      ]);
      form.querySelectorAll("[data-field-name]").forEach((wrapper) => {
        const hidden = version.value === "10"
          ? modern.has(wrapper.dataset.fieldName)
          : legacy.has(wrapper.dataset.fieldName);
        wrapper.hidden = hidden;
        wrapper.querySelectorAll("input, select, textarea").forEach((input) => {
          input.disabled = hidden;
        });
      });
    };
    version.addEventListener("change", updateCredentials);
    updateCredentials();
  });
})();
