(() => {
  "use strict";

  // Firefox/VoiceOver ignores role="alert" in initial HTML; focus ensures announcement.
  // app.js loads without defer, right before </body>, so this still runs immediately
  // after the flash-messages markup above it in the document has been parsed.
  const arrival = document.getElementById(location.hash.slice(1));
  (arrival?.hasAttribute("data-focus-on-arrival") ? arrival : document.getElementById("flash-messages"))?.focus();

  // Help Center filter: keep only matching subjects, including their collapsed text.
  const helpFilter = document.querySelector("[data-help-filter]");
  if (helpFilter) {
    const sections = Array.from(document.querySelectorAll(".help-center section[aria-labelledby]"));
    const emptyNote = document.querySelector("[data-help-empty]");
    const normalizeHelp = (value) => String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
    helpFilter.addEventListener("input", () => {
      const query = normalizeHelp(helpFilter.value.trim());
      // A typed infinitive ("publicar") should find its noun ("publicação").
      const stem = query.length > 4 ? query.replace(/(ar|er|ir|es|s)$/, "") : query;
      let visible = 0;
      sections.forEach((section) => {
        const text = normalizeHelp(section.textContent);
        const show = !query || text.includes(query) || (stem !== query && text.includes(stem));
        section.hidden = !show;
        if (show) visible += 1;
      });
      if (emptyNote) emptyNote.hidden = visible > 0;
    });
  }

  // Notification drawer triage: filter the loaded entries by severity or
  // unread state, without reloading. The drawer list is swapped by HTMX, so
  // restore the selected filter and its bulk-read scope whenever it changes.
  let notificationFilter = "";
  const notificationMatches = (entry, value) => !value
    || (value === "unread" ? Boolean(entry.dataset.unread)
      : value === "ACTION" ? Boolean(entry.dataset.actionRequired)
      : entry.dataset.severity === value);
  const applyNotificationFilter = (group) => {
    const list = group.closest("#notification-drawer-list");
    if (!list) return;
    const entries = Array.from(list.querySelectorAll(".notification-entry[data-severity]"));
    group.querySelectorAll("[data-filter-value]").forEach((chip) => {
      const value = chip.dataset.filterValue;
      chip.setAttribute("aria-pressed", String(value === notificationFilter));
      const slot = chip.querySelector("[data-filter-count]");
      if (slot) slot.textContent = entries.filter((entry) => notificationMatches(entry, value)).length;
    });
    let visible = 0;
    entries.forEach((entry) => {
      const show = notificationMatches(entry, notificationFilter);
      entry.hidden = !show;
      if (show) visible += 1;
    });
    const empty = group.querySelector("[data-filter-empty]");
    if (empty) empty.hidden = visible > 0;
    // "Mark as read" follows the severity being triaged (unread/all stay global).
    const severityInput = list.querySelector("[data-read-all-severity]");
    if (severityInput) severityInput.value = ["CRITICAL", "ACTION", "WARNING", "INFO"].includes(notificationFilter) ? notificationFilter : "";
  };
  const initializeNotificationFilters = (root) => {
    root.querySelectorAll("[data-notification-filter]").forEach(applyNotificationFilter);
  };
  initializeNotificationFilters(document);
  document.addEventListener("htmx:afterSwap", (event) => initializeNotificationFilters(event.target));
  document.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-notification-filter] [data-filter-value]");
    if (!chip) return;
    notificationFilter = chip.dataset.filterValue;
    applyNotificationFilter(chip.closest("[data-notification-filter]"));
  });

  // Phones open the list instead of a chart too narrow to read.
  if (matchMedia("(max-width: 767.98px)").matches) {
    document.querySelectorAll("a[data-narrow-href]").forEach(link => { link.href = link.dataset.narrowHref; });
  }

  document.querySelectorAll("form[data-csrf-url]").forEach(form => {
    let loading = false;
    form.addEventListener("submit", async event => {
      if (form.elements.csrfmiddlewaretoken) return;
      event.preventDefault();
      if (loading) return;
      loading = true;
      const error = form.querySelector("[data-language-error]");
      if (error) error.hidden = true;
      try {
        const response = await fetch(form.dataset.csrfUrl, { credentials: "same-origin", cache: "no-store" });
        if (!response.ok) throw new Error("CSRF token request failed");
        const { token } = await response.json();
        if (typeof token !== "string" || !token) throw new Error("Missing CSRF token");
        const input = document.createElement("input");
        input.type = "hidden"; input.name = "csrfmiddlewaretoken"; input.value = token;
        form.append(input);
        form.requestSubmit(event.submitter);
      } catch {
        if (error) error.hidden = false;
      } finally {
        loading = false;
      }
    });
  });

  const publicToggle = document.querySelector('[data-public-menu-toggle]');
  if (publicToggle) {
    const menu = document.getElementById(publicToggle.getAttribute('aria-controls'));
    const desktop = matchMedia('(min-width: 1024px)');
    const setOpen = open => {
      publicToggle.setAttribute('aria-expanded', String(open));
      menu.hidden = !desktop.matches && !open;
    };
    publicToggle.addEventListener('click', () => setOpen(publicToggle.getAttribute('aria-expanded') !== 'true'));
    publicToggle.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !desktop.matches && publicToggle.getAttribute('aria-expanded') === 'true') {
        event.preventDefault();
        setOpen(false);
      }
    });
    menu.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !desktop.matches) { setOpen(false); publicToggle.focus(); }
    });
    desktop.addEventListener('change', () => setOpen(false));
    setOpen(false);
    // The "Go to menu" shortcut opens the collapsed menu and focuses its first link.
    document.querySelectorAll(`a[href="#${menu.id}"]`).forEach(link => link.addEventListener('click', event => {
      event.preventDefault();
      if (menu.hidden) setOpen(true);
      menu.querySelector('a, button')?.focus();
    }));
  }
  document.addEventListener('click', event => {
    const dismiss = event.target.closest('[data-dismiss-message]');
    if (dismiss) dismiss.closest('[role=alert]').remove();
  });
  const initializeReading = (root = document) => {
    root.querySelectorAll('[data-scroll-region]').forEach(region => {
      region.setAttribute('role', 'region');
      region.setAttribute('tabindex', '0');
      if (!region.hasAttribute('aria-label') && !region.hasAttribute('aria-labelledby')) {
        const heading = region.closest('section, article')?.querySelector('h2, h3') || document.querySelector('h1');
        region.setAttribute('aria-label', heading?.textContent.trim() || gettext('Details'));
      }
    });

  };
  initializeReading();
  document.addEventListener('htmx:load', event => initializeReading(event.detail.elt));

  // Esc closes a workflow popover (return, decision, withdrawal...) and goes back to its button, as
  // the preferences and filters do (R4-XCUT-09).
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented) return;
    const details = event.target.closest?.('details.workflow-action[open], details.sensitive-action[open]');
    if (!details) return;
    event.preventDefault();
    details.open = false;
    details.querySelector('summary').focus();
  });

  document.querySelectorAll('[data-preferences]').forEach(details => {
    const close = () => { details.open = false; };
    details.addEventListener('keydown', event => {
      if (event.key === 'Escape' && details.open) {
        event.preventDefault(); close();
        // A summary taken out of the tab order (the management topbar) hands focus back to the account menu.
        const summary = details.querySelector('summary');
        (summary.tabIndex < 0 && document.querySelector('.user-menu-toggle') || summary).focus();
      }
    });
    details.addEventListener('focusout', () => setTimeout(() => {
      if (!details.contains(document.activeElement)) close();
    }, 0));
    document.addEventListener('click', event => { if (!details.contains(event.target)) close(); });
  });

  // The account menu's preferences item opens the topbar preferences panel.
  document.addEventListener('click', event => {
    const opener = event.target.closest('[data-preferences-open]');
    if (!opener) return;
    const preferences = document.querySelector('[data-preferences]');
    if (!preferences) return;
    const popup = opener.closest('[popover]');
    if (popup && popup.matches(':popover-open')) popup.hidePopover();
    preferences.open = true;
    preferences.querySelector('.preferences-panel button')?.focus();
  });

  // Mark the active theme and density so the choice is visible and announced.
  const syncPreferenceButtons = () => {
    const root = document.documentElement;
    document.querySelectorAll('button[data-theme-choice]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.themeChoice === root.dataset.themeChoice));
    });
    document.querySelectorAll('button[data-density-choice]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.densityChoice === root.dataset.density));
    });
  };
  syncPreferenceButtons();
  document.addEventListener('govtic:theme-change', syncPreferenceButtons);

  // In the management shell a choice is also saved on the profile, so every device opens with it.
  const savePreference = (button, name, value) => {
    const url = document.documentElement.dataset.preferencesUrl;
    const token = button.closest('[data-preferences]')?.querySelector('[name="csrfmiddlewaretoken"]')?.value;
    if (!url || !token) return;
    fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRFToken': token },
      body: new URLSearchParams({ [name]: value }),
    }).catch(() => { /* the device keeps the choice; the profile catches up on the next pick */ });
  };

  document.addEventListener('click', event => {
    const themeButton = event.target.closest('button[data-theme-choice]');
    if (themeButton && window.govticTheme) {
      window.govticTheme.setTheme(themeButton.dataset.themeChoice);
      savePreference(themeButton, 'theme', themeButton.dataset.themeChoice);
      return;
    }
    const densityButton = event.target.closest('button[data-density-choice]');
    if (densityButton && window.govticTheme) {
      window.govticTheme.setDensity(densityButton.dataset.densityChoice);
      savePreference(densityButton, 'density', densityButton.dataset.densityChoice);
    }
  });

  const withinRoot = (root, selector) => [
    ...(root.matches?.(selector) ? [root] : []),
    ...(root.querySelectorAll ? root.querySelectorAll(selector) : []),
  ];
  const initializeFormBehaviors = (root = document) => {
    withinRoot(root, 'select[name="approach"]').forEach((projectApproach) => {
      if (projectApproach.dataset.approachBound) return;
      const projectManagerRole = projectApproach.form?.elements?.manager_role
        || document.querySelector('select[name="manager_role"]');
      if (!projectManagerRole) return;
      projectApproach.dataset.approachBound = "true";
      const updateManagerRoles = () => {
        const scrum = projectApproach.value === "SCRUM";
        for (const option of projectManagerRole.options) {
          const allowed = scrum
            ? ["SCRUM_MASTER", "TECHNICAL_LEAD"].includes(option.value)
            : option.value === "PROJECT_MANAGER";
          option.hidden = !allowed;
          option.disabled = !allowed;
        }
        if (projectManagerRole.selectedOptions[0]?.disabled) {
          projectManagerRole.value = scrum ? "SCRUM_MASTER" : "PROJECT_MANAGER";
        }
      };
      projectApproach.addEventListener("change", updateManagerRoles);
      updateManagerRoles();
    });
  };
  initializeFormBehaviors();
  document.addEventListener("htmx:load", (event) => initializeFormBehaviors(event.detail.elt));

  // Resize observers measure during layout. Batch their DOM writes into the next frame so changing
  // tab controls or sticky offsets cannot start another delivery in the same layout pass.
  const observeLayout = (update) => {
    const pending = new Set();
    let frame = 0;
    return new ResizeObserver((entries) => {
      entries.forEach(({ target }) => pending.add(target));
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const targets = Array.from(pending).filter(target => target.isConnected);
        pending.clear();
        if (targets.length) update(targets);
      });
    });
  };

  // Leave the page readable if a wrapped or enlarged header fills too much of the viewport.
  const topbar = document.querySelector(".topbar");
  if (topbar) {
    const updateTopbar = () => {
      const height = topbar.offsetHeight;
      const unpinned = height > window.innerHeight * 0.35;
      topbar.toggleAttribute("data-unpinned", unpinned);
      document.documentElement.style.setProperty("--gov-topbar-height", `${height}px`);
      document.documentElement.style.setProperty("--gov-topbar-occlusion", `${unpinned ? 0 : height}px`);
    };
    observeLayout(updateTopbar).observe(topbar);
    window.addEventListener("resize", updateTopbar);
    updateTopbar();
  }

  // A record's summary rail stays in view while the main column scrolls (CSS sticky). A rail taller than the
  // space below the topbar sticks by its bottom edge instead, so none of it is ever out of reach.
  const rails = document.querySelectorAll(".detail-layout-rail");
  if (rails.length) {
    const placeRails = () => rails.forEach((rail) => {
      const below = (topbar && !topbar.hasAttribute("data-unpinned") ? topbar.offsetHeight : 0) + 16;
      rail.style.setProperty("--rail-top", `${Math.min(below, window.innerHeight - rail.offsetHeight - 16)}px`);
    });
    const railObserver = observeLayout(placeRails);
    rails.forEach((rail) => railObserver.observe(rail));
    if (topbar) railObserver.observe(topbar);
    window.addEventListener("resize", placeRails);
  }

  // A list row read as a phone card wraps its meta line; the value that ends a line hides its "·" (CSS keeps
  // its width, so nothing reflows). All positions are read before any mark is written. On desktop layouts
  // (display: table), skip the per-cell getBoundingClientRect() reflow pass altogether.
  const markLineEnds = (table) => {
    if (getComputedStyle(table).display !== "block") {
      table.querySelectorAll(":scope > tbody > tr > td[data-line-end]").forEach((cell) => cell.removeAttribute("data-line-end"));
      return;
    }
    const cells = Array.from(table.querySelectorAll(":scope > tbody > tr > td"));
    const ends = cells.map((cell) => {
      const next = cell.nextElementSibling;
      return Boolean(next) && next.getBoundingClientRect().top >= cell.getBoundingClientRect().bottom - 1;
    });
    cells.forEach((cell, index) => cell.toggleAttribute("data-line-end", ends[index]));
  };
  const cardTables = observeLayout((tables) => tables.forEach(markLineEnds));
  const observeCardTables = (root) => {
    root.querySelectorAll?.(":is(.operational-table, .operational-table--wide) table").forEach((table) => cardTables.observe(table));
  };
  observeCardTables(document);
  document.addEventListener("htmx:load", (event) => observeCardTables(event.detail.elt));

  const sidebar = document.querySelector(".sidebar");
  const toggle = document.querySelector("[data-sidebar-toggle]");

  if (sidebar && toggle) {
    const dismissButtons = document.querySelectorAll("[data-sidebar-dismiss]");
    const mobileViewport = window.matchMedia("(max-width: 1023.98px)");
    const navigation = sidebar.querySelector(":scope > nav");
    const currentLink = sidebar.querySelector('a[aria-current]');
    let sidebarHadFocus = false;
    document.addEventListener("focusin", (event) => {
      sidebarHadFocus = sidebar.contains(event.target);
    });

    const revealCurrentLink = () => {
      if (!currentLink || !navigation?.contains(currentLink)) return;
      const sidebarRect = navigation.getBoundingClientRect();
      const linkRect = currentLink.getBoundingClientRect();
      if (linkRect.top < sidebarRect.top || linkRect.bottom > sidebarRect.bottom) {
        navigation.scrollTop += linkRect.top
          - sidebarRect.top
          - ((navigation.clientHeight - linkRect.height) / 2);
      }
    };

    const background = document.querySelector(".management-main");
    const skipLinks = document.querySelectorAll(".skip-link");
    const setSidebar = (open, restoreFocus = false) => {
      const mobile = mobileViewport.matches;
      open = open && mobile;
      sidebar.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", String(open));
      document.body.classList.toggle("sidebar-open", open);
      sidebar.inert = mobile && !open;
      if (background) background.inert = open;
      skipLinks.forEach((link) => { link.inert = open; });
      if (open) {
        sidebar.setAttribute("role", "dialog");
        sidebar.setAttribute("aria-modal", "true");
        sidebar.focus({ preventScroll: true });
        revealCurrentLink();
      } else {
        sidebar.removeAttribute("role");
        sidebar.removeAttribute("aria-modal");
        if (restoreFocus) {
          (mobile ? toggle : currentLink || sidebar).focus({ preventScroll: true });
        }
      }
    };

    setSidebar(false);
    if (!mobileViewport.matches) requestAnimationFrame(revealCurrentLink);
    toggle.addEventListener("click", () => setSidebar(!sidebar.classList.contains("is-open")));
    dismissButtons.forEach((button) => button.addEventListener("click", () => setSidebar(false, true)));
    sidebar.querySelectorAll("a[href]").forEach((link) => {
      link.addEventListener("click", () => {
        if (mobileViewport.matches) setSidebar(false, true);
      });
    });
    document.addEventListener("keydown", (event) => {
      if (!sidebar.classList.contains("is-open")) return;
      if (event.key === "Escape") {
        event.preventDefault();
        setSidebar(false, true);
      } else if (event.key === "Tab") {
        const focusable = Array.from(sidebar.querySelectorAll(
          'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), summary, [tabindex="0"]',
        )).filter((element) => element.getClientRects().length && getComputedStyle(element).visibility !== "hidden");
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && (document.activeElement === first || document.activeElement === sidebar)) {
          event.preventDefault();
          last?.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first?.focus();
        }
      }
    });
    mobileViewport.addEventListener("change", () => {
      // Hiding the desktop sidebar can blur it before matchMedia fires.
      const hadSidebarFocus = sidebarHadFocus || sidebar.contains(document.activeElement);
      setSidebar(false, hadSidebarFocus);
      if (!mobileViewport.matches) revealCurrentLink();
    });
  }

  // Desktop icon rail: [data-sidebar-collapse] persists the collapsed state
  // (applied pre-paint via an inline script in base.html). While collapsed,
  // section accordions open as flyouts on hover/focus/click and the visible
  // rail destinations get tooltips; below 1024px none of this applies and the
  // off-canvas drawer above remains the only sidebar behavior.
  const collapseToggle = document.querySelector("[data-sidebar-collapse]");
  if (sidebar && collapseToggle) {
    const desktopViewport = window.matchMedia("(min-width: 1024px)");
    const root = document.documentElement;
    const STORAGE_KEY = "govtic-sidebar";
    const sections = Array.from(sidebar.querySelectorAll("details.sidebar-section"));
    const isCollapsed = () => root.dataset.sidebar === "collapsed";
    const railActive = () => isCollapsed() && desktopViewport.matches;

    const railTooltipTargets = () => Array.from(sidebar.querySelectorAll(
      ":scope > nav > a[href], details.sidebar-section > summary, .sidebar-footer a[href]",
    )).filter((element) => !element.hasAttribute("data-ui-tooltip") || element.hasAttribute("data-rail-tooltip"));

    const setRailTooltips = (enabled) => {
      if (!window.GovActionUI) return;
      if (enabled) {
        railTooltipTargets().forEach((element) => {
          const label = element.textContent.trim();
          if (!label) return;
          element.setAttribute("data-ui-tooltip", "");
          element.setAttribute("data-rail-tooltip", "");
          element.title = label;
        });
        window.GovActionUI.initialize(sidebar);
      } else {
        sidebar.querySelectorAll("[data-rail-tooltip]").forEach((element) => {
          window.GovActionUI.dispose(element);
          element.removeAttribute("data-ui-tooltip");
          element.removeAttribute("data-rail-tooltip");
          element.removeAttribute("title");
        });
      }
    };

    const syncCollapse = () => {
      const collapsed = isCollapsed();
      collapseToggle.setAttribute("aria-expanded", String(!collapsed));
      const label = collapsed ? gettext("Expand menu") : gettext("Collapse menu");
      collapseToggle.setAttribute("aria-label", label);
      collapseToggle.title = label;
      if (collapsed) {
        sections.forEach((section) => { section.open = false; });
      } else {
        const current = sidebar.querySelector("details.sidebar-section.current-branch");
        if (current) current.open = true;
      }
      setRailTooltips(railActive());
    };

    collapseToggle.addEventListener("click", () => {
      const collapsed = !isCollapsed();
      if (collapsed) root.dataset.sidebar = "collapsed";
      else delete root.dataset.sidebar;
      try {
        if (collapsed) window.localStorage.setItem(STORAGE_KEY, "collapsed");
        else window.localStorage.removeItem(STORAGE_KEY);
      } catch (error) { /* storage unavailable: session-only state */ }
      syncCollapse();
    });

    // The toggle event does not bubble; listen in the capture phase and keep
    // a single flyout open at a time while the rail is collapsed.
    sidebar.addEventListener("toggle", (event) => {
      const opened = event.target;
      if (!railActive() || !opened.open) return;
      sections.forEach((section) => {
        if (section !== opened) {
          section.open = false;
          delete section.dataset.hoverOpened;
        }
      });
    }, true);

    sections.forEach((section) => {
      section.addEventListener("mouseenter", () => {
        if (railActive() && !section.open) {
          section.open = true;
          // The click that follows a hover-open adopts the flyout instead of
          // toggling it straight back to closed.
          section.dataset.hoverOpened = "true";
        }
      });
      section.addEventListener("mouseleave", () => {
        delete section.dataset.hoverOpened;
        if (railActive() && !section.contains(document.activeElement)) section.open = false;
      });
      section.querySelector("summary").addEventListener("click", (event) => {
        if (railActive() && section.dataset.hoverOpened === "true") {
          delete section.dataset.hoverOpened;
          event.preventDefault();
        }
      });
      section.addEventListener("focusout", (event) => {
        if (!railActive()) return;
        if (event.relatedTarget && section.contains(event.relatedTarget)) return;
        section.open = false;
      });
    });

    sidebar.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !railActive()) return;
      const opened = sections.find((section) => section.open);
      if (opened) {
        event.preventDefault();
        opened.open = false;
        delete opened.dataset.hoverOpened;
        opened.querySelector("summary").focus();
      }
    });

    desktopViewport.addEventListener("change", () => setRailTooltips(railActive()));
    syncCollapse();
  }



  document.querySelectorAll("[data-auto-submit]").forEach((control) => {
    control.addEventListener("change", () => {
      if (control.form) control.form.requestSubmit();
    });
  });

  // List filters apply by themselves: a choice at once, typed text after a pause or on Enter. The
  // page reloads with the filters in its URL and gets back the open filter panel, the focused
  // control and any text typed while it loaded.
  const liveFilterKey = "govtic-live-filters";
  const liveFilters = Array.from(document.querySelectorAll(
    ".management-content :is(form.filter-toolbar, form.ppm-filters)[method='get']:not([data-filter-manual])",
  ));
  const typedFilter = (control) => control?.matches?.("input[type='search'], input[name='q'], input[type='date'], input[type='number']");
  let applyingFilters = null;
  // Without storage the filters still apply; only the panel, focus and text are not restored.
  const readFilterState = () => {
    try { return JSON.parse(sessionStorage.getItem(liveFilterKey) || "null"); } catch { return null; }
  };
  // ``submitted`` is the text sent; ``value`` is updated as the page unloads, so only text typed
  // meanwhile is applied again (never a value the server normalised, which would loop).
  const rememberFilters = (form, typedMeanwhile = false) => {
    const active = form.contains(document.activeElement) ? document.activeElement : null;
    const value = typedFilter(active) ? active.value : null;
    const saved = typedMeanwhile ? readFilterState() : null;
    try {
      sessionStorage.setItem(liveFilterKey, JSON.stringify(saved ? { ...saved, value } : {
        path: window.location.pathname,
        form: liveFilters.indexOf(form),
        focus: active?.id || "",
        submitted: value,
        value,
        open: Boolean(form.querySelector("details[open]")),
      }));
    } catch { /* storage unavailable */ }
  };
  liveFilters.forEach((form) => {
    let pause;
    const apply = () => {
      clearTimeout(pause);
      applyingFilters = form;
      rememberFilters(form);
      form.requestSubmit();
    };
    form.addEventListener("change", (event) => { if (!typedFilter(event.target)) apply(); });
    form.addEventListener("input", (event) => {
      if (!typedFilter(event.target)) return;
      clearTimeout(pause);
      pause = setTimeout(apply, 500);
    });
    form.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && event.target.matches("input")) {
        event.preventDefault();
        apply();
      }
    });
  });
  window.addEventListener("pagehide", () => { if (applyingFilters) rememberFilters(applyingFilters, true); });
  const savedFilters = readFilterState();
  try { sessionStorage.removeItem(liveFilterKey); } catch { /* storage unavailable */ }
  const restoredFilters = savedFilters?.path === window.location.pathname ? liveFilters[savedFilters.form] : null;
  if (restoredFilters) {
    if (savedFilters.open) restoredFilters.querySelector("details")?.setAttribute("open", "");
    const control = savedFilters.focus ? document.getElementById(savedFilters.focus) : null;
    if (control && restoredFilters.contains(control)) {
      control.focus({ preventScroll: true });
      if (typedFilter(control) && savedFilters.value !== null && savedFilters.value !== savedFilters.submitted) {
        control.value = savedFilters.value;
        control.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (control.type === "search" || control.type === "text") control.setSelectionRange(control.value.length, control.value.length);
    }
  }

  // Applied alternatives have one removable chip each. Draft edits stay in the picker
  // until Apply filters is submitted, so the chips continue to describe the shown rows.
  document.querySelectorAll('form[data-filter-manual]').forEach(form => {
    const selects = [...form.querySelectorAll('select[data-filter-multiple]')];
    if (!selects.length) return;
    let chips = form.querySelector('.filter-chips');
    if (!chips) {
      chips = document.createElement('ul');
      chips.className = 'filter-chips';
      chips.setAttribute('aria-label', gettext('Active filters'));
    }
    for (const select of selects) {
      [...chips.querySelectorAll('[data-filter-param]')].filter(chip => chip.dataset.filterParam === select.name).forEach(chip => chip.remove());
      const label = select.labels?.[0]?.textContent.trim() || select.name;
      for (const option of select.selectedOptions) {
        if (!option.value) continue;
        const chip = document.createElement('li');
        chip.className = 'ui-chip';
        chip.dataset.filterParam = select.name;
        const value = document.createElement('strong');
        value.textContent = option.textContent.trim();
        const remove = document.createElement('a');
        const target = new URL(location.href);
        target.searchParams.delete(select.name);
        const rest = [...select.selectedOptions].filter(item => item !== option && item.value);
        if (!rest.length) target.searchParams.append(select.name, '');
        for (const item of rest) target.searchParams.append(select.name, item.value);
        for (const key of [...target.searchParams.keys()]) if (key.startsWith('page') || key.endsWith('_page') || key === 'groups') target.searchParams.delete(key);
        remove.href = target.pathname + target.search;
        remove.className = 'ui-chip-remove';
        remove.textContent = '×';
        remove.setAttribute('aria-label', `${gettext('Remove')}: ${label}: ${option.textContent.trim()}`);
        chip.append(`${label}: `, value, remove);
        chips.append(chip);
      }
    }
    chips.hidden = !chips.children.length;
    const options = form.querySelector('.filter-options');
    if (options) options.after(chips);
    else form.after(chips);
  });

  const initializedFilters = new WeakSet();
  const initializeFilters = () => document.querySelectorAll(".filter-options").forEach((details) => {
    if (initializedFilters.has(details)) return;
    initializedFilters.add(details);
    const summary = details.querySelector("summary");
    const count = details.querySelector("[data-filter-count]");
    const panel = details.querySelector(".filter-options-body");
    const fitPanel = () => {
      if (!details.open || !panel) return;
      // Keep the action footer inside the viewport, including low toolbars on phones.
      const available = window.innerHeight - panel.getBoundingClientRect().top - 12;
      panel.style.setProperty("--filter-panel-height", `${Math.max(160, available)}px`);
    };
    details.addEventListener("toggle", fitPanel);
    window.addEventListener("resize", fitPanel);
    fitPanel();
    const updateCount = () => {
      const selected = Array.from(details.querySelectorAll("input, select"))
        .filter((control) => control.name && control.type !== "hidden" && !control.disabled
          && (control.type === "checkbox" || control.type === "radio" ? control.checked
            // The first option of a filter select is its default ("All", "Unit and subordinate units").
            : control.type === "select-one" ? control.selectedIndex > 0 : control.value));
      count.hidden = selected.length === 0;
      count.textContent = selected.length;
      count.setAttribute("aria-label", interpolate(ngettext("%s filter selected", "%s filters selected", selected.length), [selected.length]));
      summary.title = selected.map((control) => {
        const label = control.labels?.[0]?.textContent.trim() || control.getAttribute("aria-label");
        const value = control.tagName === "SELECT" ? Array.from(control.selectedOptions, option => option.textContent.trim()).join(", ") : control.value;
        return control.type === "checkbox" ? label : `${label}: ${value}`;
      }).join(" · ");
    };
    if (!count || !summary) return;
    updateCount();
    details.addEventListener("change", updateCount);
    details.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !details.open) return;
      const picker = event.target.closest('[data-field-name]')?.querySelector('select')?.tomselect;
      event.preventDefault();
      event.stopPropagation();
      if (picker?.isOpen) {
        picker.close();
        return;
      }
      details.open = false;
      summary.focus();
    }, {capture: true});
    details.addEventListener("focusout", () => {
      requestAnimationFrame(() => {
        if (!details.contains(document.activeElement)) details.open = false;
      });
    });
  });
  initializeFilters();
  document.addEventListener("htmx:load", initializeFilters);
  document.addEventListener("click", (event) => {
    document.querySelectorAll(".filter-options[open]").forEach((details) => {
      if (details.open && !details.contains(event.target)) details.open = false;
    });
  });

  const tabNavigation = document.querySelectorAll("[data-context-tabs], nav.ui-tabs-line");
  const revealTab = (navigation, current = navigation.querySelector("[aria-current]")) => {
    if (!current) return;
    const container = navigation.getBoundingClientRect();
    const link = current.getBoundingClientRect();
    if (link.left < container.left || link.right > container.right) {
      navigation.scrollLeft += link.left - container.left - (navigation.clientWidth - link.width) / 2;
    }
  };
  const tabResizeObserver = observeLayout((targets) => {
    targets.forEach((target) => {
      const navigation = target.closest("[data-context-tabs], nav.ui-tabs-line");
      revealTab(navigation);
      navigation.updateTabControls?.();
    });
  });
  tabNavigation.forEach((navigation) => {
    const shell = document.createElement("div");
    shell.className = "context-tabs-shell";
    navigation.before(shell);
    const buttons = [-1, 1].map(direction => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ui-button ui-button-secondary context-tabs-control";
      button.textContent = direction < 0 ? "‹" : "›";
      button.setAttribute("aria-label", direction < 0 ? gettext("Previous tabs") : gettext("More tabs"));
      button.title = button.getAttribute("aria-label");
      button.addEventListener("click", () => navigation.scrollBy({left: direction * navigation.clientWidth * .7}));
      // Shown only once the tabs overflow, so a bar that fits never paints them for a frame.
      button.hidden = true;
      return button;
    });
    shell.append(buttons[0], navigation, buttons[1]);
    navigation.updateTabControls = () => {
      // Against the whole row, not the bar the buttons narrowed: tabs that fit without them hide them again.
      const overflow = navigation.scrollWidth > shell.clientWidth + 1;
      buttons.forEach(button => { button.hidden = !overflow; });
      buttons[0].disabled = navigation.scrollLeft <= 1;
      buttons[1].disabled = navigation.scrollLeft + navigation.clientWidth >= navigation.scrollWidth - 1;
      // Fade the cut edge instead of slicing a label in half without a cue.
      shell.dataset.scrollState = !overflow ? "" : navigation.scrollLeft <= 1 ? "end" : navigation.scrollLeft + navigation.clientWidth >= navigation.scrollWidth - 1 ? "start" : "both";
    };
    navigation.addEventListener("scroll", navigation.updateTabControls, {passive: true});
    navigation.addEventListener("focusin", event => { revealTab(navigation, event.target.closest("a")); });
    navigation.updateTabControls();
    revealTab(navigation);
    tabResizeObserver.observe(navigation);
    // A late web font widens the tabs without resizing the bar: watch the current tab too.
    const current = navigation.querySelector("[aria-current]");
    if (current) tabResizeObserver.observe(current);
  });

  const clearPaletteRecents = () => {
    try {
      Object.keys(window.localStorage)
        .filter((key) => key.startsWith("govtic-palette-recent"))
        .forEach((key) => window.localStorage.removeItem(key));
    } catch { /* storage unavailable */ }
  };
  window.govticClearPaletteRecents = clearPaletteRecents;
  document.addEventListener("submit", (event) => {
    if (event.target?.matches?.("form[data-logout-form]")) {
      clearPaletteRecents();
    }
    const submitter = event.submitter;
    const confirmation = submitter?.dataset.confirm;
    if (confirmation && !window.confirm(confirmation)) {
      event.preventDefault();
      return;
    }
    // Scripted forms (htmx, boards, dialogs) prevent the default and guard themselves.
    const form = event.target;
    if (event.defaultPrevented || form.getAttribute("method")?.toLowerCase() !== "post" || form.hasAttribute("target")) return;
    if (form.dataset.submitted === "true") {
      event.preventDefault();
      return;
    }
    form.dataset.submitted = "true";
    if (submitter?.matches(".ui-button, .ui-menu-item")) {
      submitter.classList.add("is-loading");
      submitter.setAttribute("aria-busy", "true");
    }
    // ponytail: a download response never unloads the page, so release the lock after a pause.
    setTimeout(() => releaseSubmit(form), 10000);
  });
  const releaseSubmit = (form) => {
    delete form.dataset.submitted;
    form.querySelectorAll(".ui-button.is-loading, .ui-menu-item.is-loading").forEach((button) => {
      button.classList.remove("is-loading");
      button.removeAttribute("aria-busy");
    });
  };
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) document.querySelectorAll("form[data-submitted]").forEach(releaseSubmit);
  });

  const trackedForms = document.querySelectorAll(
    "form[data-track-unsaved], form.form-track-unsaved",
  );
  trackedForms.forEach((form) => {
    const indicator = form.querySelector("[data-unsaved-indicator]");
    const markDirty = (event) => {
      if (event.target.matches("[data-control-query], [data-searchable-query], [data-searchable-origin]")) return;
      form.dataset.dirty = "true";
      if (indicator) indicator.hidden = false;
      const savedChecks = document.querySelector("[data-saved-checks-notice]");
      if (savedChecks && savedChecks.hidden) savedChecks.hidden = false;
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
  const revealDisclosure = (hash) => {
    let target;
    try { target = document.getElementById(decodeURIComponent(hash.slice(1))); } catch { return; }
    for (let element = target; element; element = element.parentElement) {
      if (element.matches('details')) element.open = true;
    }
    return target;
  };
  revealDisclosure(location.hash);
  window.addEventListener('hashchange', () => revealDisclosure(location.hash));
  document.addEventListener('click', (event) => {
    const link = event.target.closest('a[href^="#"]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const target = revealDisclosure(link.hash);
    // WebKit's fragment navigation can focus an editor without accepting typed text.
    if (link.classList.contains('skip-link') && target?.matches('input, textarea, select')) {
      target.focus({ preventScroll: true });
    }
  });
  const openAncestors = (element) => {
    for (let parent = element.parentElement; parent; parent = parent.parentElement) {
      if (parent.matches("details")) parent.open = true;
    }
  };
  document.addEventListener('invalid', (event) => openAncestors(event.target), true);
  if (errorSummary) {
    document.querySelectorAll('[aria-invalid=true], .is-invalid').forEach(openAncestors);
    errorSummary.focus();
  }
  document.addEventListener("click", (event) => {
    const link = event.target.closest('[data-error-summary] a[href^="#"]');
    if (!link) return;
    const target = document.getElementById(decodeURIComponent(link.hash.slice(1)));
    if (!target) return;
    event.preventDefault();
    openAncestors(target);
    const control = target.matches("input, select, textarea, button")
      ? target : target.querySelector('input:not([type="hidden"]):not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled)');
    const picker = control?.tomselect;
    if (picker) picker.focus();
    else if (control) control.focus();
    else {
      target.tabIndex = -1;
      target.focus();
    }
    (picker?.wrapper || target).scrollIntoView({ block: "center" });
  });

  const showEmptyControlSelection = (picker) => {
    const empty = document.createElement("p");
    empty.className = "control-picker-empty";
    empty.dataset.controlEmpty = "";
    empty.textContent = gettext("No controls selected.");
    picker.querySelector("[data-control-selected]").replaceChildren(empty);
  };
  const resetControlOption = (picker, id) => {
    const option = Array.from(picker?.querySelectorAll("[data-control-option]") || [])
      .find((candidate) => candidate.dataset.controlId === id);
    if (!option) return;
    option.disabled = false;
    option.classList.remove("is-selected");
    option.querySelector(".control-option-action").textContent = gettext("Add");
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
        showEmptyControlSelection(picker);
      }
      picker.dispatchEvent(new Event("change", { bubbles: true }));
      (picker.querySelector("[data-control-remove]") || picker.querySelector("[data-control-query]")).focus();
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
    const label = document.createElement("div");
    label.className = "control-chip";
    label.dataset.controlChip = option.dataset.controlId;
    const checkbox = document.createElement("input");
    checkbox.type = "hidden";
    checkbox.name = picker.dataset.fieldName;
    checkbox.value = option.dataset.controlId;
    const copy = document.createElement("span");
    const strong = document.createElement("strong");
    strong.textContent = option.dataset.controlCode;
    strong.className = "record-code";
    strong.translate = false;
    copy.append(strong, document.createTextNode(` — ${option.dataset.controlTitle}`));
    const small = document.createElement("small");
    small.textContent = option.dataset.controlDomain;
    if (option.dataset.controlOwner) small.textContent += interpolate(gettext("· Initial owner/executor: %(value0)s"), {value0: option.dataset.controlOwner}, true);
    copy.appendChild(small);
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.controlRemove = "";
    button.setAttribute(
      "aria-label",
      interpolate(gettext("Remove %(value0)s"), { value0: option.dataset.controlCode }, true),
    );
    button.textContent = gettext("×");
    label.append(checkbox, copy, button);
    picker.querySelector("[data-control-selected]").appendChild(label);
    option.disabled = true;
    option.classList.add("is-selected");
    option.querySelector(".control-option-action").textContent = gettext("Selected");
    picker.dispatchEvent(new Event("change", { bubbles: true }));
    button.focus();
  });

  const searches = new WeakMap();
  const searchPicker = (event) => event.detail.target?.closest("[data-control-picker]");
  const searchStatus = (picker, message, busy, failed = false) => {
    const results = picker.querySelector("[data-control-results]");
    results.setAttribute("aria-busy", String(busy));
    results.inert = busy || failed;
    picker.querySelector("[data-control-status]").textContent = message;
    picker.querySelector("[data-control-retry]").hidden = !failed;
  };
  const invalidateSearch = (picker) => {
    const previous = searches.get(picker);
    searches.delete(picker);
    previous?.xhr.abort();
  };
  document.addEventListener("input", (event) => {
    if (!event.target.matches("[data-control-query]")) return;
    const picker = event.target.closest("[data-control-picker]");
    invalidateSearch(picker);
    searchStatus(picker, gettext("Searching for controls..."), true);
  });
  // Capture before HTMX serializes the changed catalog and starts its request.
  document.addEventListener("change", (event) => {
    if (!event.target.matches("[data-control-catalog]")) return;
    const picker = event.target.form?.querySelector("[data-control-picker]");
    if (!picker) return;
    invalidateSearch(picker);
    showEmptyControlSelection(picker);
    picker.querySelector("[data-control-query]").value = "";
    picker.querySelector("[data-control-results]").replaceChildren();
    picker.dispatchEvent(new Event("change", { bubbles: true }));
  }, true);
  document.addEventListener("htmx:beforeRequest", (event) => {
    const picker = searchPicker(event);
    if (!picker) return;
    searches.set(picker, { xhr: event.detail.xhr, path: event.detail.requestConfig.path });
    searchStatus(picker, gettext("Searching for controls..."), true);
  });
  document.addEventListener("htmx:beforeSwap", (event) => {
    const picker = searchPicker(event);
    if (!picker) return;
    if (searches.get(picker)?.xhr !== event.detail.xhr) {
      event.detail.shouldSwap = false;
      return;
    }
    if (event.detail.xhr.responseURL && new URL(event.detail.xhr.responseURL).pathname === "/account/login/") {
      event.detail.shouldSwap = false;
      event.detail.isError = true;
    }
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    const picker = searchPicker(event);
    if (!picker || searches.get(picker)?.xhr !== event.detail.xhr) return;
    const failed = !event.detail.successful;
    searchStatus(picker, failed
      ? gettext("Could not fetch controls. Try again.")
      : gettext("Search complete."), false, failed);
  });
  document.addEventListener("htmx:afterSwap", (event) => {
    const picker = searchPicker(event);
    if (!picker) return;
    const selected = new Set(Array.from(picker.querySelectorAll("[data-control-chip]"), (chip) => chip.dataset.controlChip));
    picker.querySelectorAll("[data-control-option]").forEach((option) => {
      option.disabled = selected.has(option.dataset.controlId);
      option.classList.toggle("is-selected", option.disabled);
      option.querySelector(".control-option-action").textContent = option.disabled ? gettext("Selected") : gettext("Add");
    });
    // Pagination replaces the button that had focus.
    if (!document.activeElement || document.activeElement === document.body) {
      picker.querySelector("[data-control-query]").focus();
    }
  });
  document.addEventListener("click", (event) => {
    const retry = event.target.closest("[data-control-retry]");
    if (!retry) return;
    const picker = retry.closest("[data-control-picker]");
    const query = picker.querySelector("[data-control-query]");
    const previous = searches.get(picker);
    query.focus();
    if (previous) {
      htmx.ajax("GET", previous.path, { source: query, target: picker.querySelector("[data-control-results]") })
        .catch(() => { /* afterRequest already displays the request failure. */ });
    }
  });

  const initializeDynamicFormRules = (root = document) => {
    withinRoot(root, "[data-glpi-form]").forEach((form) => {
      if (form.dataset.glpiBound) return;
      const version = form.querySelector("[data-glpi-version]");
      if (!version) return;
      form.dataset.glpiBound = "true";
      const updateCredentials = () => {
        form.dataset.version = version.value;
        const modern = new Set([
          "api_version",
          "client_id",
          "client_secret",
          "oauth_username",
          "oauth_password",
        ]);
        form.querySelectorAll("[data-field-name]").forEach((wrapper) => {
          const hidden = version.value === "10" && modern.has(wrapper.dataset.fieldName);
          wrapper.hidden = hidden;
          wrapper.querySelectorAll("input, select, textarea").forEach((input) => {
            input.disabled = hidden;
          });
        });
      };
      version.addEventListener("change", updateCredentials);
      updateCredentials();
    });

    withinRoot(root, "[data-measurement-months]").forEach((start) => {
      if (start.dataset.measurementBound) return;
      const end = start.form?.elements.period_end;
      const partial = start.form?.elements.initial_partial;
      if (!end) return;
      start.dataset.measurementBound = "true";
      const update = () => {
        if (!start.value || partial?.checked) return;
        const [year, month, day] = start.value.split("-").map(Number);
        const months = Number(start.dataset.measurementMonths);
        const lastDay = new Date(Date.UTC(year, month - 1 + months + 1, 0)).getUTCDate();
        const finish = new Date(Date.UTC(year, month - 1 + months, Math.min(day, lastDay)));
        if (finish.getUTCDate() === day) finish.setUTCDate(finish.getUTCDate() - 1);
        end.value = finish.toISOString().slice(0, 10);
        end.dispatchEvent(new Event("change", { bubbles: true }));
      };
      start.addEventListener("change", update);
      partial?.addEventListener("change", update);
    });

    // A checkbox that makes other fields irrelevant hides them (a manual executor has no endpoint or secret);
    // a select does so for the value in data-hides-when (an organizational plan has no unit),
    // or per value with "value:name" entries (a referral route shows only the fields it uses).
    withinRoot(root, "[data-hides-fields]").forEach((box) => {
      if (box.dataset.hidesBound) return;
      box.dataset.hidesBound = "true";
      const rules = box.dataset.hidesFields.split(" ").map((entry) => entry.split(":"));
      const names = rules.map((rule) => rule.at(-1));
      const update = () => {
        const all = "hidesWhen" in box.dataset ? box.value === box.dataset.hidesWhen : box.checked;
        const hidden = rules.filter((rule) => (rule.length > 1 ? box.value === rule[0] : all)).map((rule) => rule.at(-1));
        box.form?.querySelectorAll("[data-field-name]").forEach((wrapper) => {
          if (!names.includes(wrapper.dataset.fieldName)) return;
          const hide = hidden.includes(wrapper.dataset.fieldName);
          wrapper.hidden = hide;
          wrapper.querySelectorAll("input, select, textarea").forEach((input) => {
            if (hide) {
              if (!input.disabled) {
                input.disabled = true;
                input.dataset.hidesDisabled = "true";
              }
            } else if (input.dataset.hidesDisabled === "true") {
              delete input.dataset.hidesDisabled;
              input.disabled = false;
            }
          });
        });
      };
      box.addEventListener("change", update);
      update();
    });

    // A field mandatory only in some cases carries its rule (see field_presentation): any one token is enough.
    // "name=value" | "name" (set) | "name~" (changed since the page loaded). The server still validates.
    withinRoot(root, "[data-required-when]").forEach((box) => {
      if (box.dataset.requiredWhenBound) return;
      const form = box.closest("form");
      const mark = box.querySelector("[data-required-mark]");
      if (!form || !mark) return;
      box.dataset.requiredWhenBound = "true";
      const control = box.querySelector("input:not([type=hidden]), select, textarea");
      const read = (name) => {
        const field = form.elements[name];
        return !field ? "" : field.type === "checkbox" ? (field.checked ? field.value : "") : field.value;
      };
      const tokens = box.dataset.requiredWhen.trim().split(/\s+/).map((token) => token.match(/^([^=~]+)(~|=(.*))?$/));
      // A refused form reloads with the posted values; the server then sends the record's own values.
      const baseline = JSON.parse(box.dataset.requiredInitial || "{}");
      const initial = Object.fromEntries(tokens.map(([, name]) => [name, name in baseline ? baseline[name] : read(name)]));
      // The section menu entry of a tab whose only mandatory fields are conditional carries its own mark.
      const heading = box.closest(".form-section")?.querySelector(":scope > h2[id], :scope > summary[id]");
      const tab = heading && form.querySelector(`[data-form-sections-nav] a[href="#${CSS.escape(heading.id)}"] [data-required-mark]`);
      const update = () => {
        const required = tokens.some(([, name, rule, value]) =>
          rule === "~" ? read(name) !== initial[name] : rule ? read(name) === value : read(name) !== "");
        // A field the server just refused stays marked, even when its rule compares with the reloaded values.
        mark.hidden = !(required || box.querySelector(".ui-error"));
        control?.setAttribute("aria-required", String(required));
        if (tab) tab.hidden = ![...heading.closest(".form-section").querySelectorAll("[data-required-mark]")].some((item) => !item.hidden);
      };
      form.addEventListener("input", update);
      form.addEventListener("change", update);
      update();
    });

    withinRoot(root, "[data-formset-add]").forEach((button) => { button.hidden = false; });
  };
  initializeDynamicFormRules();
  document.addEventListener("htmx:load", (event) => initializeDynamicFormRules(event.detail.elt));

  // Toast notifications. Server responses can trigger one via the HTMX
  // header HX-Trigger: {"govticToast": {"message": "…", "tone": "success"}}
  // and client code can call window.govticToast(message, tone).
  // Created up front: a live region added together with its first message is not announced.
  const toastRegion = document.createElement("div");
  toastRegion.className = "ui-toast-region";
  toastRegion.setAttribute("aria-live", "polite");
  document.body.append(toastRegion);
  const TOAST_TONES = { success: "check-circle", error: "x-circle", info: "info" };
  const showToast = (message, tone = "info") => {
    if (!message) return;
    const toast = document.createElement("div");
    toast.className = `ui-toast ui-toast-${tone in TOAST_TONES ? tone : "info"}`;
    const iconName = TOAST_TONES[tone] || "info";
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("class", "icon");
    icon.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    const sprite = document.body.dataset.iconSprite || "/static/img/icons.svg";
    use.setAttribute("href", `${sprite}#${iconName}`);
    icon.append(use);
    const body = document.createElement("div");
    body.className = "ui-toast-body";
    body.textContent = message;
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.className = "ui-button ui-button-icon ui-button-quiet ui-button-small";
    dismiss.setAttribute("aria-label", gettext("Close"));
    dismiss.textContent = "×";
    const remove = () => {
      toast.classList.add("is-leaving");
      setTimeout(() => toast.remove(), 200);
    };
    dismiss.addEventListener("click", remove);
    toast.append(icon, body, dismiss);
    // A modal dialog sits in the top layer and makes the page inert, so the toast has to live inside it.
    const host = document.querySelector("dialog:modal") || document.body;
    if (toastRegion.parentElement !== host) host.append(toastRegion);
    toastRegion.append(toast);
    let timer = setTimeout(remove, 6000);
    const hold = () => clearTimeout(timer);
    const resume = () => {
      if (!toast.matches(":hover, :focus-within")) timer = setTimeout(remove, 6000);
    };
    toast.addEventListener("mouseenter", hold);
    toast.addEventListener("focusin", hold);
    toast.addEventListener("mouseleave", resume);
    toast.addEventListener("focusout", resume);
  };
  window.govticToast = showToast;
  // <button data-copy="element-id"> copies that field's value (or text) to the clipboard.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-copy]");
    const source = button && document.getElementById(button.dataset.copy);
    if (!source) return;
    const failed = () => {
      source.select?.();
      showToast(gettext("Copy failed. Select the text and copy it manually."), "error");
    };
    // The Clipboard API exists only in secure contexts (HTTPS or localhost).
    if (!navigator.clipboard) return failed();
    navigator.clipboard.writeText(source.value ?? source.textContent).then(
      () => showToast(gettext("Copied."), "success"),
      failed,
    );
  });
  // htmx failures were silent: the drawer stayed on "Loading…" and polling just stopped updating.
  let lastRequestError = 0;
  const requestFailed = (event) => {
    const message = gettext("Unable to complete the request. Try again.");
    const loading = event.detail?.target?.querySelector?.(".notification-drawer-loading");
    if (loading) loading.textContent = message;
    // Polling retries every few seconds; one toast per outage window is enough.
    const now = Date.now();
    if (now - lastRequestError > 15000) {
      showToast(message, "error");
      lastRequestError = now;
    }
  };
  document.body.addEventListener("htmx:responseError", requestFailed);
  document.body.addEventListener("htmx:sendError", requestFailed);
  document.body.addEventListener("htmx:timeout", requestFailed);
  document.body.addEventListener("govticToast", (event) => {
    const detail = event.detail || {};
    if (typeof detail === "string") showToast(detail);
    else showToast(detail.message, detail.tone);
  });
})();

function responsibilityKey(name) {
  // Match the steps form's Django slugify before replacing separators with underscores.
  const ascii = name
    .normalize("NFKD")
    .replace(/[^\x00-\x7f]/g, "")
    .toLowerCase()
    .replace(/[^\w\s\x1c-\x1f-]/g, "");
  const key = ascii.replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 78);
  if (!key) return "r_1";
  return /^[a-z]/.test(key) ? key : `r_${key}`.slice(0, 80);
}

function syncResponsibilityPerformers(form) {
  const template = form?.dataset.responsibilityBindingLabel;
  if (!template) return;
  const rows = [];
  const seen = new Set();
  for (const nameInput of form.querySelectorAll('input[name^="responsibilities-"][name$="-name"]')) {
    const prefix = nameInput.name.slice(0, -"-name".length);
    const del = form.querySelector(`input[name="${prefix}-DELETE"]`);
    const name = nameInput.value.trim();
    if (!name || del?.checked) continue;
    const rawKey = form.querySelector(`input[name="${prefix}-key"]`)?.value.trim() || "";
    if (rawKey) seen.add(rawKey);
    rows.push({ name, rawKey });
  }
  const active = [];
  for (const row of rows) {
    let key = row.rawKey || responsibilityKey(row.name);
    if (!row.rawKey && seen.has(key)) {
      const base = key.slice(0, 74);
      let suffix = 2;
      while (seen.has(`${base}_${suffix}`)) suffix += 1;
      key = `${base}_${suffix}`;
    }
    seen.add(key);
    active.push({ key, name: row.name });
  }
  for (const select of form.querySelectorAll('select[name^="steps-"][name$="-performer"]')) {
    const group = select.querySelector('option[value="starter"]')?.closest("optgroup");
    if (!group) continue;
    const previous = select.value;
    for (const opt of group.querySelectorAll("option[data-dynamic-responsibility]")) opt.remove();
    const existing = new Set([...select.options].map((opt) => opt.value));
    for (const { key, name } of active) {
      const value = `binding:${key}`;
      if (existing.has(value)) continue;
      const option = document.createElement("option");
      option.value = value;
      option.textContent = template.replace("{name}", name);
      option.dataset.dynamicResponsibility = key;
      group.append(option);
    }
    if (previous && [...select.options].some((opt) => opt.value === previous)) {
      select.value = previous;
    }
  }
}

// <button data-formset-add="prefix"> adds a row to that formset: a copy of its <template data-formset-empty>
// (the empty form, __prefix__ the next index, __number__ its row number) before the button.
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-formset-add]");
  const prefix = button?.dataset.formsetAdd;
  const total = prefix && button.form?.querySelector(`[name="${prefix}-TOTAL_FORMS"]`);
  const template = total && button.form.querySelector(`template[data-formset-empty="${prefix}"]`);
  if (!template) return;
  const index = Number(total.value);
  const rows = document.createElement("div");
  rows.innerHTML = template.innerHTML.replaceAll("__prefix__", index).replaceAll("__number__", index + 1);
  const added = [...rows.children];
  button.before(...added);
  total.value = index + 1;
  syncResponsibilityPerformers(button.form);
  added.forEach((element) => {
    window.htmx?.process?.(element);
    element.dispatchEvent(new CustomEvent("htmx:load", { bubbles: true, detail: { elt: element } }));
  });
  added[0]?.querySelector("input:not([type=hidden]), select, textarea")?.focus();
});
for (const eventName of ["input", "change"]) {
  document.addEventListener(eventName, (event) => {
    const field = event.target;
    if (!(field instanceof HTMLInputElement) || !field.form?.dataset.responsibilityBindingLabel) return;
    if (/^responsibilities-\d+-(name|DELETE)$/.test(field.name)) {
      syncResponsibilityPerformers(field.form);
    }
  });
}
