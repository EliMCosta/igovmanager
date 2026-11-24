const { expect } = require("@playwright/test");

const PASSWORD = process.env.ACCEPTANCE_PASSWORD || "GovTicDemo!2026";

async function loadTranslations(page) {
  const options = { headers: { "Accept-Language": "en-US" } };
  const response = await page.request.get("/jsi18n/", options);
  expect(response.status()).toBe(200);
  const home = await page.request.get("/", options);
  expect(home.status()).toBe(200);
  const locale = (await home.text()).match(/<script id="locale-config"[^>]*>([\s\S]*?)<\/script>/);
  expect(locale).not.toBeNull();
  const service = await page.request.get("/static/js/localization.js");
  expect(service.status()).toBe(200);
  // Run the real localization service against the page's locale-config payload.
  const config = JSON.stringify(JSON.stringify(JSON.parse(locale[1])));
  const element = `{ getElementById: () => ({ textContent: ${config} }) }`;
  const content = `${await response.text()}\n((document) => {${await service.text()}})(${element});`;
  await page.addInitScript({ content });
  await page.addScriptTag({ content });
}

// Standalone setContent fixtures must use the same action assets as the shells.
async function loadActionUI(page) {
  const response = await page.request.get("/");
  expect(response.status()).toBe(200);
  const templates = (await response.text()).match(/<template\b[^>]*\bdata-action-icon="[^"]+"[^>]*>[\s\S]*?<\/template>/g);
  expect(templates?.length).toBeGreaterThan(0);
  await page.evaluate(markup => document.body.insertAdjacentHTML("beforeend", markup), templates.join("\n"));
  for (const path of ["static/vendor/floating-ui.core.min.js", "static/vendor/floating-ui.dom.min.js", "static/js/action-ui.js"]) {
    await page.addScriptTag({ path });
  }
}

// Register the navigation before submitting: a completed click need not mean
// that the POST has committed or its redirected document has loaded.
async function submitAndWait(page, submit, { timeout } = {}) {
  await Promise.all([
    page.waitForNavigation({ waitUntil: "domcontentloaded", timeout }),
    submit.click({ timeout }),
  ]);
}

async function submitProjectCard(form, activate) {
  const page = form.page();
  const target = new URL(await form.getAttribute("action"), page.url()).pathname;
  const [response] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST" && new URL(response.url()).pathname === target),
    activate(),
  ]);
  expect(response.ok()).toBe(true);
}

async function login(page, username, { totp = "", password = PASSWORD } = {}) {
  await page.goto("/account/login/", { waitUntil: "domcontentloaded" });
  const usernameField = page.getByLabel(/^username/i);
  await expect(usernameField).toBeFocused();
  await usernameField.fill(username);
  await page.getByLabel(/^password/i).fill(password);
  if (totp) {
    await page.locator(".login-totp > summary").click();
    await page.getByLabel(/TOTP code/i).fill(totp);
  }
  // Directory authentication and the redirected management page are separate server requests.
  const timeout = 90000;
  const [response] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST" &&
      new URL(response.url()).pathname === "/account/login/", { timeout }),
    submitAndWait(page, page.getByRole("button", { name: "Sign in", exact: true }), { timeout }),
  ]);
  await response.finished();
}

// Scoped pages carry the analysis context in the querystring (core/unit_scope.py).
// Partitioned lists (PARTITION_ROUTES) list units and organizational records together: scope_content "all".
const DEFAULT_SCOPE = { scope_unit: "all", scope_mode: "subtree", scope_content: "local" };
const PARTITIONED_SCOPE = { ...DEFAULT_SCOPE, scope_content: "all" };

// Compare the path (string or RegExp) and the complete set of query parameters, in any order.
async function expectPage(page, pathname, params = DEFAULT_SCOPE) {
  await expect(page).toHaveURL(url => {
    const entries = [...url.searchParams];
    const path = typeof pathname === "string" ? url.pathname === pathname : pathname.test(url.pathname);
    return path && entries.length === Object.keys(params).length &&
      entries.every(([key, value]) => params[key] === value);
  });
}

// Attribute selectors for scope links, which may append the analysis context querystring.
const hrefTo = path => `:is([href="${path}"], [href^="${path}?"])`;
const endsWith = (attribute, suffix) => `:is([${attribute}$="${suffix}"], [${attribute}*="${suffix}?"])`;

// Administrators start at Settings, people who work tasks at Tasks, and readers at the
// first group overview they can read (governance/management_views/overview.py:index).
async function expectManagementHome(page, { settings = false, overview = "" } = {}) {
  const [path, heading] = settings ? ["/manage/settings/", "Settings"]
    : overview ? [`/manage/${overview}/overview/`, / · Overview$/] : ["/manage/tasks/", "Tasks"];
  await expectPage(page, path);
  await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
}

// The management topbar has no Preferences button: its account menu opens the panel. Public pages keep the button.
async function openPreferences(page) {
  const preferences = page.locator("[data-preferences]");
  if ((await preferences.getAttribute("open")) !== null) return;
  if (await page.locator(".topbar [data-preferences]").count()) {
    await page.locator('[data-menu-toggle][aria-controls="user-menu-popup"]').click();
    await page.locator("[data-preferences-open]").click();
  } else {
    await preferences.locator("summary").click();
  }
}

async function setLanguage(page, code, effectiveLanguage = code) {
  await openPreferences(page);
  await page.locator("#language-select").selectOption(code);
  await submitAndWait(page, page.locator(".language-selector button[type=submit]"));
  await expect(page.locator("html")).toHaveAttribute("lang", effectiveLanguage);
}

// Sectioned forms show one section at a time; open the one holding `field` from the form menu.
async function reveal(field) {
  for (const disclosure of await field.locator('xpath=ancestor::details').all()) {
    if (!(await disclosure.evaluate(element => element.open))) await disclosure.locator(':scope > summary').click();
  }
  const id = await field.evaluate(element => {
    const section = element.closest(".form-section[hidden]");
    return section ? section.querySelector('[id$="_section"]').id : null;
  });
  if (id) await field.page().locator(`[data-form-sections-nav] a[href="#${id}"]`).click();
  return field;
}

async function resetSession(page) {
  await page.context().clearCookies();
  await page.goto("/account/login/", { waitUntil: "domcontentloaded" });
}

async function csrfToken(page) {
  const cookies = await page.context().cookies();
  const csrf = cookies.find((cookie) => cookie.name === "csrftoken");
  if (!csrf) {
    throw new Error("No CSRF cookie was issued for the authenticated session.");
  }
  return csrf.value;
}

async function apiList(page, url) {
  const items = [];
  while (url) {
    const response = await page.request.get(url);
    expect(response.status(), url).toBe(200);
    const payload = await response.json();
    items.push(...paginatedResults(payload));
    url = Array.isArray(payload) ? null : payload.next;
  }
  return items;
}

function paginatedResults(payload) {
  return Array.isArray(payload) ? payload : payload.results || [];
}

// A control is open in one active campaign at a time (compliance/services/workflow.py): cancel
// the campaigns an interrupted earlier run left open on it, keeping the synthetic seed's.
async function releaseControl(page, programControl, keep) {
  const api = "/api/v1/management/compliance/";
  const holding = new Set((await apiList(page, `${api}assessments/`))
    .filter(item => item.program_control === programControl && !["APPROVED", "REMOVED"].includes(item.state))
    .map(item => item.campaign));
  for (const campaign of await apiList(page, `${api}campaigns/`)) {
    if (!holding.has(campaign.id) || campaign.id === keep || campaign.status !== "ACTIVE") continue;
    const response = await page.request.post(`${api}campaigns/${campaign.id}/cancel/`, {
      data: { reason: "Left open by an interrupted acceptance run" },
      headers: { "X-CSRFToken": await csrfToken(page) },
    });
    expect(response.status(), await response.text()).toBe(200);
  }
}

// The institution's calendar date, `days` from today (toISOString would give the UTC date).
function localDate(days = 0) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "America/Sao_Paulo" }).format(
    new Date(Date.now() + days * 86_400_000),
  );
}

function dateTimeInForm(ms, timeZone = "America/Sao_Paulo") {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone,
    dateStyle: "short",
    timeStyle: "medium",
    hourCycle: "h23",
  }).format(ms).replace(" ", "T");
}

// A one-page PDF with an exact cross-reference table: uploads are parsed strictly (governance/services/files.py).
function onePagePdf() {
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
  ];
  let body = "%PDF-1.4\n";
  const offsets = objects.map((object, index) => {
    const offset = body.length;
    body += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return offset;
  });
  const xref = body.length;
  body += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  body += offsets.map(offset => `${String(offset).padStart(10, "0")} 00000 n \n`).join("");
  body += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(body);
}

module.exports = {
  onePagePdf,
  submitAndWait,
  submitProjectCard,
  apiList,
  loadTranslations,
  loadActionUI,
  PASSWORD,
  csrfToken,
  dateTimeInForm,
  DEFAULT_SCOPE,
  endsWith,
  expectManagementHome,
  expectPage,
  PARTITIONED_SCOPE,
  hrefTo,
  localDate,
  login,
  openPreferences,
  paginatedResults,
  releaseControl,
  resetSession,
  reveal,
  setLanguage,
};
