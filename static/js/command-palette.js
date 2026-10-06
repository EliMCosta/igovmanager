(() => {
  "use strict";

  // Quick navigation palette: opens with Ctrl/Cmd+K, "/" outside editable
  // fields, or the topbar search button ([data-dialog-open="command-palette"]).
  // Destinations are rendered by the server in the command-palette-entries
  // JSON island and already respect the user's capabilities.

  const dialog = document.getElementById("command-palette");
  const input = document.getElementById("command-palette-input");
  const results = document.getElementById("command-palette-results");
  const status = document.getElementById("command-palette-status");
  const dataIsland = document.getElementById("command-palette-entries");
  if (!dialog || !input || !results || !status || !dataIsland) return;

  let entries = [];
  try {
    const parsed = JSON.parse(dataIsland.textContent);
    if (Array.isArray(parsed)) entries = parsed.filter((entry) => entry && entry.url && entry.label);
  } catch (error) {
    entries = [];
  }

  // Recents are kept per user and dropped at sign-out: record titles must not
  // show up for the next person using the same browser.
  const RECENTS_PREFIX = "govtic-palette-recent";
  const RECENTS_KEY = `${RECENTS_PREFIX}:${dialog.dataset.userKey || "anonymous"}`;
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
  const recordVisit = (entry) => {
    if (!entry || !entry.url) return;
    const recents = readRecents().filter((item) => item.url !== entry.url);
    recents.unshift({ label: entry.label, url: entry.url, section: entry.section || "", record: Boolean(entry.record), at: Date.now() });
    try {
      window.localStorage.setItem(RECENTS_KEY, JSON.stringify(recents.slice(0, 8)));
    } catch (error) { /* storage unavailable: recents are kept only in memory */ }
  };
  recordVisit(entries.find((entry) => entry.url === window.location.pathname));
  // Detail pages (a UUID or number in the path) join the recent list under their heading.
  if (/\/([0-9a-f-]{36}|\d+)\/$/.test(window.location.pathname)) {
    const heading = document.querySelector("main h1");
    const title = heading ? heading.textContent.trim().replace(/\s+/g, " ") : "";
    if (title) recordVisit({ label: title.slice(0, 120), url: window.location.pathname, section: gettext("Records"), record: true });
  }

  const filterEntries = (query) => {
    const tokens = normalize(query).split(/\s+/).filter(Boolean);
    if (!tokens.length) return entries.slice();
    const scored = [];
    for (const entry of entries) {
      const label = normalize(entry.label);
      const haystack = `${label} ${normalize(entry.section)}`;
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
  const searchRecords = (query) => {
    window.clearTimeout(searchTimer);
    if (searchController) searchController.abort();
    if (!searchUrl || query.length < 3) {
      records = [];
      recordsQuery = query;
      return;
    }
    searchTimer = window.setTimeout(async () => {
      searchController = new AbortController();
      try {
        const response = await fetch(`${searchUrl}?${new URLSearchParams({ q: query })}`, {
          headers: { Accept: "application/json" },
          signal: searchController.signal,
        });
        if (!response.ok) return;
        const data = await response.json();
        if (input.value.trim() !== query) return;
        records = Array.isArray(data.results) ? data.results.filter((entry) => entry && entry.url && entry.label) : [];
        recordsQuery = query;
        render();
      } catch (error) { /* aborted or offline: keep the page results */ }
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

  const render = () => {
    const query = input.value.trim();
    const matches = filterEntries(query);
    const found = recordsQuery === query ? records : [];
    results.replaceChildren();
    let firstOption = null;

    const makeOption = (entry) => {
      const option = document.createElement("a");
      option.className = "command-palette-option";
      option.href = entry.url;
      option.id = `command-palette-option-${++sequence}`;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", "false");
      const label = document.createElement("span");
      label.className = "command-palette-option-label";
      label.textContent = entry.label;
      option.append(label);
      if (entry.section) {
        const section = document.createElement("span");
        section.className = "command-palette-option-section";
        section.textContent = entry.section;
        option.append(section);
      }
      option.addEventListener("click", () => recordVisit(entry));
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
        .map((recent) => entries.find((entry) => entry.url === recent.url) || (recent.record ? recent : null))
        .filter(Boolean);
      if (recents.length) {
        const group = makeGroup(gettext("Recent"));
        recents.forEach((entry) => group.append(makeOption(entry)));
        results.append(group);
        listed = matches.filter((entry) => !recents.some((recent) => recent.url === entry.url));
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
      items.forEach((entry) => group.append(makeOption(entry)));
      results.append(group);
    }
    if (!matches.length && !found.length) {
      const empty = document.createElement("p");
      empty.className = "command-palette-empty";
      empty.textContent = gettext("No results found.");
      results.append(empty);
    }
    const total = matches.length + found.length;
    status.textContent = total
      ? interpolate(ngettext("%(count)s result found", "%(count)s results found", total), { count: total }, true)
      : gettext("No results found.");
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
    render();
    searchRecords(input.value.trim());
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
    setActive(null);
  });

  render();
})();
