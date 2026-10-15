const { test, expect } = require("@playwright/test");
const { login } = require("./helpers");

// Every page an account can reach by following links must render on the production stack:
// no error status, no script error or CSP violation, no failed asset or partial. GET only;
// actions are POST views, and downloads and notification state changes are not followed.
const SKIP = /\/(download|file|open|read|read-all|export|diagram|graph)\/|\/file\/[^/]+\/$/;
const ID = /^(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
// The workflow catalog documents and monitors hundreds of keys with the same templates: sample 15 of each.
const KEYED = /^\/manage\/portfolio\/processes\/(reference|monitoring)\/([^/]+)/;
const sampled = { reference: new Set(), monitoring: new Set() };

function shape(path) {
  const keyed = path.match(KEYED);
  if (keyed) {
    const keys = sampled[keyed[1]];
    if (keys.size < 15) keys.add(keyed[2]);
    if (!keys.has(keyed[2])) path = path.replace(KEYED, "/manage/portfolio/processes/$1/:key");
  }
  return path.split("/").map(part => (ID.test(part) ? ":id" : part)).join("/");
}

function watch(page, origin) {
  const problems = [];
  page.on("pageerror", error => problems.push(`script error: ${error.message}`));
  page.on("console", message => {
    // The runner reaches the stack over plain HTTP at http://proxy:8080, where Chrome ignores COOP and says so.
    if (message.type() === "error" && !message.text().includes("origin was untrustworthy")) {
      problems.push(`console: ${message.text()}`);
    }
  });
  page.on("response", response => {
    const url = new URL(response.url());
    if (url.origin === origin && response.status() >= 400 && response.request().resourceType() !== "document") {
      problems.push(`${response.status()} ${url.pathname}`);
    }
  });
  return problems;
}

async function links(page) {
  const hrefs = await page.locator('a[href^="/manage/"]').evaluateAll(anchors =>
    anchors.filter(anchor => !anchor.hasAttribute("download")).map(anchor => anchor.getAttribute("href")));
  return hrefs.filter(href => !SKIP.test(new URL(href, "http://x").pathname));
}

test("every linked management page renders for the all-capability operator", async ({ page, baseURL }) => {
  test.setTimeout(30 * 60_000);
  await login(page, "operator.local");
  const problems = watch(page, new URL(baseURL).origin);
  const queue = ["/manage/", "/manage/help/", "/manage/notifications/", "/manage/my-access/"];
  const seen = new Set(queue.map(href => shape(new URL(href, "http://x").pathname)));
  const failures = [];
  for (let index = 0; index < queue.length; index += 1) {
    const href = queue[index];
    problems.length = 0;
    let response;
    try {
      response = await page.goto(href);
    } catch (error) {
      // Links to generated files are followed as downloads, not pages.
      if (error.message.includes("Download is starting")) continue;
      throw error;
    }
    // Settle late partials and charts before reading the page's links; polling pages never idle.
    await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
    const found = [...(response.status() >= 400 ? [`${response.status()}`] : []), ...problems];
    for (const problem of found) console.log(`${href}: ${problem}`);
    failures.push(...found.map(problem => `${href}: ${problem}`));
    for (const next of await links(page)) {
      const key = shape(new URL(next, "http://x").pathname);
      if (!seen.has(key)) {
        seen.add(key);
        queue.push(next);
      }
    }
  }
  console.log(`page sweep: ${queue.length} page shapes visited`);
  expect(queue.length).toBeGreaterThan(200);
  expect(failures).toEqual([]);
});

// Menus show only what each role may open: every sidebar link opens for the persona that sees it.
for (const username of [
  "admin.local", "ana.admin", "bruno.governanca", "carla.conformidade", "diego.arquiteto", "elena.contratos",
  "fabio.fiscal", "gina.editorial", "hugo.auditor", "iris.leitora", "joao.multifuncao", "katia.tic",
  "marta.projetos",
]) {
  test(`${username} opens every link of its menu`, async ({ page }) => {
    await login(page, username);
    await page.goto("/manage/");
    const menu = await page.locator('#managementSidebar a[href^="/manage/"]').evaluateAll(anchors =>
      [...new Set(anchors.map(anchor => anchor.getAttribute("href")))]);
    expect(menu.length).toBeGreaterThan(1);
    const failures = [];
    for (const href of menu) {
      const response = await page.request.get(href);
      if (response.status() !== 200) failures.push(`${response.status()} ${href}`);
    }
    expect(failures).toEqual([]);
  });
}
