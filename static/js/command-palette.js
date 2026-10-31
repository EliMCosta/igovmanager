(() => {
  "use strict";

  // Quick navigation palette: opens with Ctrl/Cmd+K, "/" outside editable
  // fields, or the topbar search button ([data-dialog-open="command-palette"]).
  // Destinations are rendered by the server in the command-palette-entries
  // JSON island and already respect the user's capabilities; actions come in
  // command-palette-actions, and those with an action instead of a url (the
  // scope, the theme) run here.

  const dialog = document.getElementById("command-palette");
  const input = document.getElementById("command-palette-input");
  const results = document.getElementById("command-palette-results");
  const status = document.getElementById("command-palette-status");
  const dataIsland = document.getElementById("command-palette-entries");
  if (!dialog || !input || !results || !status || !dataIsland) return;

  const scopeSelector = document.querySelector("[data-analysis-selector]");
  const themeChoice = (action) => document.querySelector(`[data-theme-choice="${action.slice("theme:".length)}"]`);
  const runnable = (entry) => !entry.action
    || (entry.action === "scope" && Boolean(scopeSelector))
    || (entry.action.startsWith("theme:") && Boolean(themeChoice(entry.action)));
  const island = (element) => {
    try {
      const parsed = JSON.parse(element?.textContent || "[]");
      return Array.isArray(parsed) ? parsed : [];
    } catch (error) {
      return [];
    }
  };
  // Actions (command-palette-actions) come first, then the destinations. Actions never join the recents.
  const actions = island(document.getElementById("command-palette-actions")).map((entry) => ({ ...entry, command: true }));
  const entries = [...actions, ...island(dataIsland)]
    .filter((entry) => entry && (entry.url || entry.action) && entry.label && runnable(entry));
  const pathOf = (url) => {
    try { return new URL(url, window.location.origin).pathname; } catch (error) { return url; }
  };
  const run = (entry) => {
    window.govticDialog.close("command-palette");
    if (entry.action === "scope") {
      scopeSelector.open = true;
      scopeSelector.querySelector("select, input:not([type=hidden])")?.focus();
    } else {
      themeChoice(entry.action).click();
    }
  };
  // Mac keyboards show the Command key.
  const shortcut = document.querySelector("[data-palette-shortcut]");
  if (shortcut && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent)) shortcut.textContent = "⌘ K";

  // Recents are kept per user and dropped at sign-out: record titles must not
  // show up for the next person using the same browser.
  const RECENTS_PREFIX = "govtic-palette-recent";
  const RECENTS_KEY = `${RECENTS_PREFIX}-v2:${dialog.dataset.userKey || "anonymous"}`;
  const RECORD_RECENT_MAX_AGE = 30 * 24 * 60 * 60 * 1000;
  const clearRecents = () => {
    try {
      Object.keys(window.localStorage)
        .filter((key) => key.startsWith(RECENTS_PREFIX))
        .forEach((key) => window.localStorage.removeItem(key));
    } catch (error) { /* storage unavailable */ }
  };
  try { window.localStorage.removeItem(RECENTS_PREFIX); } catch (error) { /* storage unavailable */ }
  document.querySelectorAll("form[data-logout-form]").forEach((form) => form.addEventListener("submit", clearRecents));
  const normalize = (value) => String(value || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase();

  const readRecents = () => {
    try {
      const parsed = JSON.parse(window.localStorage.getItem(RECENTS_KEY) || "[]");
      if (!Array.isArray(parsed)) return [];
      const now = Date.now();
      return parsed.filter((item) => item && (!item.record || now - Number(item.at || 0) < RECORD_RECENT_MAX_AGE));
    } catch (error) {
      return [];
    }
  };
  // Keep only document context, never arbitrary filters, tokens or external destinations.
  const recordUrl = (raw) => {
    try {
      const source = new URL(raw, window.location.origin);
      if (source.origin !== window.location.origin) return null;
      const url = new URL(source.pathname, window.location.origin);
      for (const key of ["foundation", "plan", "revision", "section", "tab"]) {
        const value = source.searchParams.get(key);
        const valid = ["foundation", "plan", "revision"].includes(key)
          ? /^[0-9a-f-]{36}$/i.test(value || "") : /^[a-z_-]{1,40}$/i.test(value || "");
        if (valid) url.searchParams.set(key, value);
      }
      return url.pathname + url.search;
    } catch (error) { return null; }
  };
  const recentKey = (entry) => entry.record ? recordUrl(entry.url) : pathOf(entry.url);
  const recordVisit = (entry) => {
    if (!entry || !entry.url || entry.command) return;
    const url = entry.record ? recordUrl(entry.url) : entry.url;
    if (!url) return;
    entry = { ...entry, url };
    const recents = readRecents().filter((item) => recentKey(item) !== recentKey(entry));
    recents.unshift({ label: entry.label, url: entry.url, section: entry.section || "", icon: entry.icon || "", record: Boolean(entry.record), at: Date.now() });
    try {
      window.localStorage.setItem(RECENTS_KEY, JSON.stringify(recents.slice(0, 8)));
    } catch (error) { /* storage unavailable: recents are kept only in memory */ }
  };
  recordVisit(entries.find((entry) => entry.url && pathOf(entry.url) === window.location.pathname));
  // Detail pages (a UUID or number in the path) join the recent list under their heading, with
  // the icon of the page that lists them.
  if (/\/([0-9a-f-]{36}|\d+)\/$/.test(window.location.pathname)) {
    const heading = document.querySelector("main h1");
    const title = heading ? heading.textContent.trim().replace(/\s+/g, " ") : "";
    const owner = entries
      .filter((entry) => entry.url && !entry.command && window.location.pathname.startsWith(pathOf(entry.url)))
      .sort((a, b) => pathOf(b.url).length - pathOf(a.url).length)[0];
    const context = heading?.dataset.paletteContext?.trim();
    const label = [title, context].filter(Boolean).join(" · ");
    const target = new URL(heading?.dataset.paletteUrl || window.location.href, window.location.origin);
    for (const key of ["tab", "section"]) {
      if (new URLSearchParams(window.location.search).has(key)) target.searchParams.set(key, new URLSearchParams(window.location.search).get(key));
    }
    if (title) recordVisit({ label, url: target.href, section: gettext("Records"), icon: owner?.icon || "history", record: true });
  }

  const filterEntries = (query) => {
    const tokens = normalize(query).split(/\s+/).filter(Boolean);
    if (!tokens.length) return entries.slice();
    const scored = [];
    for (const entry of entries) {
      const label = normalize(entry.label);
      const haystack = `${label} ${normalize(entry.section)} ${normalize(entry.keywords)}`;
      if (!tokens.every((token) => haystack.includes(token))) continue;
      let score = 10;
      if (tokens.every((token) => label.startsWith(token))) score = 0;
      else if (tokens.every((token) => label.includes(token))) score = 3;
      scored.push({ entry, score });
    }
    scored.sort((a, b) => a.score - b.score || a.entry.label.length - b.entry.label.length);
    return scored.map((item) => item.entry);
  };

  // Records (tasks, projects, contracts...) come from the server as the user types.
  const searchUrl = dialog.dataset.searchUrl;
  let records = [];
  let recordsQuery = "";
  let searchTimer = null;
  let searchController = null;
  let recordsPending = false;
  const searchRecords = (query) => {
    window.clearTimeout(searchTimer);
    if (searchController) searchController.abort();
    searchController = null;
    recordsPending = false;
    if (!searchUrl || query.length < 3) {
      records = [];
      recordsQuery = query;
      return;
    }
    const controller = new AbortController();
    searchController = controller;
    recordsPending = true;
    searchTimer = window.setTimeout(async () => {
      try {
        const response = await fetch(`${searchUrl}?${new URLSearchParams({ q: query })}`, {
          headers: { Accept: "application/json" },
          signal: controller.signal,
        });
        if (!response.ok) return;
        const data = await response.json();
        if (controller.signal.aborted || input.value.trim() !== query) return;
        records = Array.isArray(data.results) ? data.results.filter((entry) => entry && entry.url && entry.label) : [];
        recordsQuery = query;
      } catch (error) {
        // Aborted or offline: keep the page results and offer the fallback.
      } finally {
        if (searchController === controller) {
          recordsPending = false;
          render();
        }
      }
    }, 250);
  };

  let sequence = 0;
  const options = () => Array.from(results.querySelectorAll('[role="option"]'));

  const setActive = (option) => {
    results.querySelectorAll('[aria-selected="true"]').forEach((item) => item.setAttribute("aria-selected", "false"));
    if (option) {
      option.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  };

  const sprite = dialog.dataset.icons;
  const makeIcon = (name) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `${sprite}#${name}`);
    svg.append(use);
    return svg;
  };

  const render = () => {
    const query = input.value.trim();
    // The theme already in use is not offered again.
    const currentTheme = `theme:${document.documentElement.dataset.themeChoice || "system"}`;
    const matches = filterEntries(query).filter((entry) => entry.action !== currentTheme);
    const found = recordsQuery === query ? records : [];
    results.replaceChildren();
    let firstOption = null;

    // Under its own section's heading an option does not repeat the section.
    const makeOption = (entry, heading = "") => {
      const option = document.createElement("a");
      option.className = "command-palette-option";
      option.href = entry.url || "#";
      option.id = `command-palette-option-${++sequence}`;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", "false");
      if (entry.icon && sprite) option.append(makeIcon(entry.icon));
      const label = document.createElement("span");
      label.className = "command-palette-option-label";
      label.textContent = entry.label;
      option.append(label);
      if (entry.section && entry.section !== heading) {
        const section = document.createElement("span");
        section.className = "command-palette-option-section";
        section.textContent = [entry.section, entry.keywords].filter(Boolean).join(" · ");
        option.append(section);
      }
      option.addEventListener("click", (event) => {
        if (!entry.action) {
          recordVisit(entry);
          return;
        }
        event.preventDefault();
        run(entry);
      });
      firstOption = firstOption || option;
      return option;
    };
    const makeGroup = (title) => {
      const group = document.createElement("div");
      group.className = "command-palette-group";
      group.setAttribute("role", "presentation");
      const heading = document.createElement("p");
      heading.className = "command-palette-heading";
      heading.textContent = title;
      group.append(heading);
      return group;
    };

    if (found.length) {
      const group = makeGroup(gettext("Records"));
      found.forEach((entry) => group.append(makeOption({ ...entry, record: true })));
      results.append(group);
    }
    let listed = matches;
    if (!query) {
      const recents = readRecents()
        .map((recent) => recent.record
          ? (recordUrl(recent.url) ? { ...recent, url: recordUrl(recent.url) } : null)
          : entries.find((entry) => entry.url && pathOf(entry.url) === pathOf(recent.url)))
        .filter(Boolean);
      if (recents.length) {
        const group = makeGroup(gettext("Recent"));
        recents.forEach((entry) => group.append(makeOption(entry)));
        results.append(group);
        listed = matches.filter((entry) => !recents.includes(entry));
      }
    }
    const groups = new Map();
    listed.forEach((entry) => {
      const key = entry.section || "";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(entry);
    });
    for (const [section, items] of groups) {
      const group = makeGroup(section || gettext("General"));
      items.forEach((entry) => group.append(makeOption(entry, section)));
      results.append(group);
    }
    if (!matches.length && !found.length) {
      const empty = document.createElement("p");
      empty.className = "command-palette-empty";
      empty.textContent = recordsPending ? gettext("Loading") : gettext("No results found.");
      results.append(empty);
      // A dead end helps no one: offer the frequent destinations this person
      // may open (entries already respect their read rules) and the Help Center.
      const suggestions = entries.filter((entry) => entry.url && !entry.command).slice(0, 5);
      if (dialog.dataset.helpUrl) {
        suggestions.push({ label: gettext("Open the Help Center"), url: dialog.dataset.helpUrl, section: gettext("Help"), icon: "help" });
      }
      if (suggestions.length && !recordsPending) {
        const group = makeGroup(gettext("Try one of these pages"));
        suggestions.forEach((entry) => group.append(makeOption(entry)));
        results.append(group);
      }
    }
    const total = matches.length + found.length;
    status.textContent = total
      ? interpolate(ngettext("%(count)s result found", "%(count)s results found", total), { count: total }, true)
      : recordsPending ? gettext("Loading") : gettext("No results found.");
    setActive(firstOption);
  };

  const moveActive = (delta) => {
    const list = options();
    if (!list.length) return;
    const current = list.findIndex((option) => option.getAttribute("aria-selected") === "true");
    const next = current < 0
      ? (delta > 0 ? 0 : list.length - 1)
      : (current + delta + list.length) % list.length;
    setActive(list[next]);
  };

  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") { event.preventDefault(); moveActive(1); } else if (event.key === "ArrowUp") { event.preventDefault(); moveActive(-1); } else if (event.key === "Home") { event.preventDefault(); setActive(options()[0] || null); } else if (event.key === "End") { event.preventDefault(); setActive(options().at(-1) || null); } else if (event.key === "Enter") {
      const active = results.querySelector('[aria-selected="true"]') || options()[0];
      if (active) {
        event.preventDefault();
        active.click();
      }
    }
  });
  input.addEventListener("input", () => {
    searchRecords(input.value.trim());
    render();
  });

  const openPalette = () => {
    input.value = "";
    render();
    window.govticDialog.open("command-palette");
    input.focus({ preventScroll: true });
  };

  document.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (dialog.open) input.focus({ preventScroll: true });
      else openPalette();
      return;
    }
    if (event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey && !dialog.open) {
      const target = event.target;
      const editable = target && (
        target.isContentEditable || target.closest?.("input, textarea, select")
      );
      if (!editable) {
        event.preventDefault();
        openPalette();
      }
    }
  });

  document.addEventListener("click", (event) => {
    const opener = event.target.closest('[data-dialog-open="command-palette"]');
    if (!opener) return;
    input.value = "";
    render();
    requestAnimationFrame(() => input.focus({ preventScroll: true }));
  });

  dialog.addEventListener("close", () => {
    input.value = "";
    searchRecords("");
    setActive(null);
  });

  render();
})();
