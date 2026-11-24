const { test, expect } = require("@playwright/test");
const { endsWith, expectPage, hrefTo, login, PARTITIONED_SCOPE, PASSWORD, submitAndWait } = require("./helpers");

test("API discovery and resources use the same groups as the pages", async ({ page }) => {
  await login(page, "operator.local");
  const index = await page.request.get("/api/v1/");
  expect(index.status()).toBe(200);
  const resources = await index.json();
  for (const path of [
    "tasks/",
    "tasks/pool-policies/",
    "governance/guiding-documents/",
    "management/compliance/programs/",
    "management/risks/",
    "portfolio/services/",
    "portfolio/projects/",
    "operation/publications/",
    "settings/integrations/glpi/",
  ]) {
    const url = resources[path.slice(0, -1)];
    expect(new URL(url).pathname).toBe(`/api/v1/${path}`);
    const response = await page.request.get(url);
    expect(response.status(), path).toBe(200);
    expect(response.headers()["content-type"]).toContain("application/json");
  }
  for (const path of ["projects/", "compliance/programs/", "governance/risks/", "integrations/connections/", "settings/integrations/connections/"]) {
    expect((await page.request.get(`/api/v1/${path}`, { maxRedirects: 0 })).status()).toBe(404);
  }
});

test("restricted area follows the grouped hierarchy end to end", async ({ page, browserName }, testInfo) => {
  test.setTimeout(90000);
  await page.goto("/");
  const menuToggle = page.getByRole("button", { name: "Open menu", exact: true });
  if (await menuToggle.isVisible()) await menuToggle.click();
  await expect(page.locator('a[href="/manage/"]')).toBeVisible();
  await login(page, "operator.local");
  await page.goto("/manage/?tab=planning");
  await expectPage(page, "/manage/tasks/");

  for (const path of [
    "/manage/tasks/",
    "/manage/governance/guiding-documents/",
    "/manage/management/compliance/",
    "/manage/portfolio/projects/",
    "/manage/operation/publications/",
    "/manage/settings/",
    "/manage/governance/overview/",
  ]) {
    const link = page.locator(`#managementSidebar a${hrefTo(path)}:not(.sidebar-brand)`);
    const group = link.locator("xpath=ancestor::details");
    if (await group.count() && await group.getAttribute("open") === null) {
      await group.locator("summary").click();
    }
    await link.click();
    const partitioned = /guiding-documents|\/compliance\/$|publications/.test(path);
    await expectPage(page, path, ...(partitioned ? [PARTITIONED_SCOPE] : []));
    await expect(link).toHaveAttribute("aria-current", "page");
    if (path !== "/manage/governance/overview/") {
      await expect(page.locator(".management-breadcrumbs")).toBeVisible();
    }
    const links = await page.locator('a[href], form[action]').evaluateAll(elements =>
      elements.map(element => element.getAttribute("href") || element.getAttribute("action")),
    );
    expect(links.filter(url => url.startsWith("/management/"))).toEqual([]);
  }

  await page.locator('[data-dialog-open="command-palette"]').click();
  await page.locator("#command-palette-input").fill("Tasks");
  await page.locator(`#command-palette-results ${hrefTo("/manage/tasks/")}`).click();
  await expectPage(page, "/manage/tasks/");
  await page.screenshot({ path: testInfo.outputPath("manage-hierarchy.png"), fullPage: true });

  for (const path of ["/manage/help/", "/manage/notifications/"]) {
    expect((await page.goto(path)).status()).toBe(200);
    await expect(page.locator(".management-breadcrumbs")).toBeVisible();
  }

  await page.goto("/manage/operation/exports/");
  const fileLink = page.locator(`main a[href^="/manage/operation/exports/"]${endsWith("href", "/download/")}`).first();
  await expect(fileLink).toBeVisible();
  const fileURL = new URL(await fileLink.getAttribute("href"), page.url()).href;
  const downloadReady = page.waitForEvent("download").then(async download => {
    expect(await download.failure()).toBeNull();
    expect(download.suggestedFilename()).toBeTruthy();
  });
  // Linux WebKit can present a CSV attachment inline. Verify the response from the actual click.
  const exported = browserName === "webkit" ? Promise.any([
    downloadReady,
    page.waitForResponse(response => response.url() === fileURL).then(async response => {
      expect(response.status()).toBe(200);
      expect(await response.headerValue("content-disposition")).toMatch(/attachment;.*filename="?[^";]+/i);
      expect((await response.body()).length).toBeGreaterThan(0);
    }),
  ]) : downloadReady;
  await fileLink.click();
  await exported;

  const removed = await page.request.get("/management/", { maxRedirects: 0 });
  expect(removed.status()).toBe(404);
});

for (const language of ["en", "pt-br", "es"]) {
  test(`English paths remain canonical with the ${language} interface`, async ({ browser, baseURL }, testInfo) => {
    const context = await browser.newContext({ baseURL, locale: "en-US" });
    const page = await context.newPage();
    try {
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.goto("/account/login/");
      // Set the anonymous cookie before login without changing account preferences.
      await page.locator("details").filter({ has: page.locator("#language-select") }).locator("summary").click();
      await page.locator("#language-select").selectOption(language);
      await submitAndWait(page, page.locator(".language-selector button[type=submit]"));
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page).toHaveURL(/\/account\/login\/$/);

      await page.locator("[name=username]").fill("admin.local");
      await page.locator("[name=password]").fill(PASSWORD);
      await page.locator(".login-card button[type=submit]").click();
      // Administrators land on Settings.
      await expectPage(page, "/manage/settings/");
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page.locator(`a${hrefTo("/manage/settings/")}`).first()).toBeAttached();
      expect(await page.locator('a[href^="/gestao/"], form[action^="/conta/"]').count()).toBe(0);
      if (language === "en") {
        await expect(page.locator("main")).not.toContainText("vencida(s)");
        await expect(page.locator("main")).not.toContainText("impedido(s)");
      }
      await page.screenshot({ path: testInfo.outputPath(`management-${language}.png`), fullPage: true });

      const health = await page.request.get("/account/ready/");
      expect(health.status()).toBe(200);
      expect((await health.json()).status).toBe("ok");
      expect((await page.request.get("/conta/pronto/")).status()).toBe(404);
      expect(errors).toEqual([]);
    } finally {
      await context.close();
    }
  });
}
