const { expect, test } = require("@playwright/test");

const { login, resetSession } = require("./helpers");

async function expectNoDocumentOverflow(page) {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(
    dimensions.clientWidth + 1,
  );
}

async function expectOneCurrentPerNavigation(page, selector) {
  const regions = page.locator(selector);
  for (let index = 0; index < (await regions.count()); index += 1) {
    await expect(regions.nth(index).locator('[aria-current="page"]')).toHaveCount(
      1,
    );
  }
}

for (const width of [1440, 390]) {
  test(`configuration-only administrator starts at Settings at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await login(page, "admin.local");
    await expect(page).toHaveURL(url => url.pathname === "/manage/settings/");
    await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
    const sidebar = page.locator(".sidebar");
    if (width < 768) await page.getByRole("button", { name: "Open menu", exact: true }).click();
    const sections = sidebar.getByRole("navigation", { name: "Management sections" });
    await expect(sections.getByRole("link")).toHaveText(["Settings", "Tasks"]);
    await expect(sections.locator('[aria-current="page"]')).toHaveText("Settings");
    await expect(sidebar.locator(".sidebar-section")).toHaveCount(0);
    await expect(sidebar.locator(".sidebar-settings")).toHaveCount(0);
    await expectNoDocumentOverflow(page);
    await page.screenshot({
      path: testInfo.outputPath("admin-settings.png"), fullPage: width >= 768, animations: "disabled",
    });
    await sections.getByRole("link", { name: "Tasks", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Tasks", exact: true })).toBeVisible();
    await page.goto("/manage/settings/users/");
    if (width < 768) await page.getByRole("button", { name: "Open menu", exact: true }).click();
    await expect(sections.locator('[aria-current="location"]')).toHaveText("Settings");
  });
}

test("compliance connects first-line and second-line work lists", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  const destinations = [
    [
      "/manage/management/compliance/effective-controls/",
      "Effective controls",
    ],
    [
      "/manage/management/compliance/tracking/",
      "Compliance pending items",
    ],
    ["/manage/management/compliance/programs/", "Programs and baselines"],
    ["/manage/management/compliance/campaigns/", "Campaigns"],
    ["/manage/management/compliance/assessments/", "Control assessments"],
    ["/manage/management/compliance/evidence/", "Evidence"],
    ["/manage/management/compliance/external-audits/", "External audits"],
    [
      "/manage/management/compliance/audit-reports/",
      "Audit reports",
    ],
    ["/manage/management/compliance/findings/", "Findings and actions"],
  ];

  for (const [url, heading] of destinations) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: new RegExp(`^${heading}`) })).toBeVisible();
    await expect(page.locator(".module-navigation-desktop")).toBeVisible();
  }

  const localNavigation = page.locator(".module-navigation-desktop");
  for (const label of [
    "Summary",
    "Prepare",
    "Assess",
    "External audits",
    "Findings and actions",
    "Reports",
  ]) {
    await expect(localNavigation.getByRole("link", { name: label, exact: true })).toHaveCount(1);
  }
  await expectOneCurrentPerNavigation(
    page,
    ".module-navigation-desktop nav:visible",
  );
  await expect(localNavigation.getByRole("link", { name: "Exports", exact: true })).toHaveCount(0);

  await page.goto("/manage/management/compliance/findings/");
  const internalFindings = page.locator('section[aria-labelledby="internal-findings-title"]');
  const externalFindings = page.locator('section[aria-labelledby="external-findings-title"]');
  await expect(internalFindings).toBeVisible();
  await expect(externalFindings).toBeVisible();
  await expect(internalFindings.locator('tbody a[href*="/findings/"]').first()).toBeVisible();
  await expect(externalFindings.locator('tbody a[href*="/findings/"]').first()).toBeVisible();
  await expect(
    internalFindings.getByText("Register external finding", { exact: true }),
  ).toHaveCount(0);
  await expect(
    externalFindings.getByText("Register external finding", { exact: true }),
  ).toBeVisible();
});

for (const width of [1440, 390]) {
  test(`exports stay in data and compliance reports in compliance at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await login(page, "operator.local");
    await page.goto("/manage/operation/exports/");
    const sidebar = page.locator(".sidebar");
    await expect(sidebar.locator("details[open] > summary")).toHaveText("Data");
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Exports");
    await expect(page.getByRole("heading", { name: "Exports", exact: true })).toBeVisible();
    // Exports has a single page: no tab row.
    await expect(page.locator(".module-navigation")).toHaveCount(0);
    await expectNoDocumentOverflow(page);

    await page.goto("/manage/management/compliance/");
    const navigation = page.locator(
      width < 768 ? ".module-navigation-mobile" : ".module-navigation-desktop",
    );
    if (width < 768) await navigation.locator("summary").click();
    await navigation.getByRole("link", { name: "Reports", exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === "/manage/management/compliance/reports/");
    await expect(page.getByRole("heading", { name: "Compliance reports", exact: true })).toBeVisible();
    const breadcrumbs = page.locator(".management-breadcrumbs");
    await expect(breadcrumbs).toContainText("Compliance");
    await expect(breadcrumbs.locator('a[href*="/manage/operation/overview/"]')).toHaveCount(0);
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Compliance");
    await expectNoDocumentOverflow(page);

    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Reports");
    const creationMenu = page.locator(".creation-menu");
    if (await creationMenu.count()) await creationMenu.locator("summary").click();
    await page.locator('#content a[href*="/reports/create/"]').first().click();
    await expect(page.getByRole("heading", { name: "Export compliance results" })).toBeVisible();
    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Reports");
    await page.getByRole("link", { name: "Cancel", exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === "/manage/management/compliance/reports/");
    await expect(page.getByRole("heading", { name: "Compliance reports", exact: true })).toBeVisible();
    await expectNoDocumentOverflow(page);
  });
}

test("planning provides local navigation and six workspace areas", async ({
  page,
}) => {
  await login(page, "bruno.governanca");
  await page.goto("/manage/management/strategy/");
  const localNavigation = page.locator(".module-navigation-desktop");
  await expect(localNavigation.getByRole("link", { name: "Cycles", exact: true })).toBeVisible();
  await expect(localNavigation.getByRole("link", { name: "Demands and value" })).toBeVisible();
  await expect(
    localNavigation.getByRole("link", { name: "Strategic IT objectives" }),
  ).toBeVisible();

  await page.getByRole("link", { name: /ACE-PLAN-2026/ }).first().click();
  const phases = page.getByRole("navigation", { name: "Planning phases" });
  await expect(phases.getByRole("link")).toHaveCount(6);
  await expect(phases.locator('[aria-current="page"]')).toHaveCount(1);
  await phases.getByRole("link", { name: "Plan", exact: true }).click();
  await expect(phases.locator('[aria-current="page"]')).toHaveText("Plan");
  await expect(
    localNavigation.getByRole("link", { name: "Strategic IT objectives", exact: true }),
  ).toBeVisible();
});

test("inspectors and editors enter the consolidated lists directly", async ({
  page,
}) => {
  await login(page, "fabio.fiscal");
  let response = await page.goto("/manage/portfolio/contracts/performance-reviews/");
  expect(response.status()).toBe(200);
  await expect(page.getByLabel("Assigned to me")).toBeChecked();
  if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
  await expect(page.getByRole("combobox", { name: "Status", exact: true })).toBeVisible();
  await expect(page.locator("#content").getByRole("combobox", { name: "Unit", exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Contract", exact: true })).toBeVisible();
  await expect(page.getByLabel("Reference month")).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Contract execution monitoring",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");

  await resetSession(page);
  await login(page, "gina.editorial");
  response = await page.goto("/manage/operation/publications/prepare/");
  expect(response.status()).toBe(200);
  const sourceTypes = await page.locator("#publication-source-type option").evaluateAll(options => options.map(option => option.value).sort());
  expect(sourceTypes).toEqual(["CONTRACT", "GUIDING_DOCUMENT", "PAGE", "PLAN", "PROCESS", "SERVICE", "SUPPLIER"]);
  if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
  await expect(page.locator("#content").getByRole("combobox", { name: "Unit", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /^(Ready|Update draft)$/ }).first()).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Prepare content",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");
});

test("independent auditors inspect traceability and compliance without operational actions", async ({
  page,
}) => {
  await login(page, "hugo.auditor");
  for (const [url, heading] of [
    ["/manage/operation/queue/", "Processing queue"],
    ["/manage/settings/integrations/", "GLPI integrations"],
    ["/manage/operation/audit/", "Audit trail"],
  ]) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: new RegExp(`^${heading}`) })).toBeVisible();
  }

  const assurance = await page.goto("/manage/grc/overview/");
  expect(assurance.status()).toBe(200);
  await expect(page.getByRole("link", { name: "New program", exact: true })).toHaveCount(0);
});

test("viewers receive no mutation actions", async ({ page }) => {
  await login(page, "iris.leitora");
  await page.goto("/manage/portfolio/services/");
  await expect(page.getByRole("link", { name: "New service" })).toHaveCount(0);
});

test("local navigation and phases remain accessible at 390, 768, and 1440px", async ({
  page,
}) => {
  await login(page, "operator.local");
  await page.goto("/manage/management/strategy/");
  const cycleUrl = await page
    .getByRole("link", { name: /ACE-PLAN-2026/ })
    .first()
    .getAttribute("href");
  expect(cycleUrl).toBeTruthy();

  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/manage/management/compliance/campaigns/");
    await expectNoDocumentOverflow(page);

    if (width === 390) {
      const disclosure = page.locator(".module-navigation-mobile");
      await expect(disclosure).toBeVisible();
      await disclosure.locator("summary").focus();
      await expect(disclosure.locator("summary")).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(disclosure).toHaveAttribute("open", "");
      await expectOneCurrentPerNavigation(
        page,
        ".module-navigation-mobile nav:visible",
      );
    } else {
      await expect(page.locator(".module-navigation-desktop")).toBeVisible();
      await expectOneCurrentPerNavigation(
        page,
        ".module-navigation-desktop nav:visible",
      );
      const firstLink = page
        .locator(".module-navigation-desktop nav:visible")
        .first()
        .getByRole("link")
        .first();
      await firstLink.focus();
      await expect(firstLink).toBeFocused();
    }

    await page.goto("/manage/management/compliance/findings/");
    await expectNoDocumentOverflow(page);
    await expect(page.locator(".module-navigation-secondary")).toHaveCount(0);
    if (width === 390) {
      await expect(page.locator(".module-navigation-mobile summary")).toHaveText("Compliance: Findings and actions");
      await page.locator(".module-navigation-mobile summary").click();
      await expect(page.locator('.module-navigation-mobile [aria-current="page"]')).toHaveText("Findings and actions");
    } else {
      const complianceNavigation = page.locator(".module-navigation-desktop");
      await expect(complianceNavigation).toBeVisible();
      await expect(
        complianceNavigation.getByRole("link", { name: "Findings and actions", exact: true }),
      ).toHaveAttribute("aria-current", "page");
    }

    await page.goto(cycleUrl);
    await expectNoDocumentOverflow(page);
    if (width === 390) {
      await expect(page.getByLabel("Planning phase", { exact: true })).toBeVisible();
      await expect(page.getByRole("navigation", { name: "Planning phases" })).toBeHidden();
    } else {
      const phases = page.getByRole("navigation", { name: "Planning phases" });
      await expect(phases).toBeVisible();
      await expect(phases.locator('[aria-current="page"]')).toHaveCount(1);
      await expect(page.getByLabel("Planning phase", { exact: true })).toBeHidden();
    }
  }
});

test("dashboard drill-downs are focusable and responsive", async ({ page }) => {
  await login(page, "operator.local");

  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/manage/management/overview/");
    await expectNoDocumentOverflow(page);
    await expect(
      page.getByRole("heading", { name: "Management · Overview", level: 1 }),
    ).toBeVisible();
    const metricLinks = page.locator(".metric-card a");
    expect(await metricLinks.count()).toBeGreaterThan(8);
    // A neutral value reads as ink, not as a link; an off-target value takes its tone's colour instead.
    const metricValue = page.locator(".metric-card:not(.metric-attention, .metric-danger) .metric-value-link").first();
    const metricDetail = page.locator(".metric-card small a").first();
    await expect(metricValue).toHaveCSS("color", "rgb(39, 46, 57)");
    await expect(metricValue).toHaveCSS("text-decoration-line", "none");
    await expect(metricDetail).toHaveCSS("text-decoration-line", "none");
    await metricValue.hover();
    await expect(metricValue).toHaveCSS("text-decoration-line", "none");
    await metricLinks.first().focus();
    await expect(metricLinks.first()).toBeFocused();

    await page.goto(
      "/manage/management/compliance/effective-controls/?issue=no-test",
    );
    await expectNoDocumentOverflow(page);
    await expect(
      page.getByRole("heading", { name: "Effective controls", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Filter applied:", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: "Clear filters" }).first().focus();
    await expect(
      page.getByRole("link", { name: "Clear filters" }).first(),
    ).toBeFocused();

    await page.goto("/manage/management/compliance/tracking/");
    await expectNoDocumentOverflow(page);
    if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
    await expect(page.getByRole("combobox", { name: "Type", exact: true })).toBeVisible();
    await expect(page.getByRole("combobox", { name: "Deadline", exact: true })).toBeVisible();
  }

  const inventory = await page.goto(
    "/manage/management/topology/inventory/?type=relations",
  );
  expect(inventory.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Topology inventory", exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Type", { exact: true })).toHaveValue("relations");
});

test("each group has an overview and preserves the selected unit", async ({ page }) => {
  await login(page, "carla.conformidade");
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/manage/governance/overview/");
    const scope = page.locator("#management-unit-scope");
    async function selectScope(value) {
      await page.locator("[data-analysis-selector] > summary").click();
      await scope.selectOption(value);
      await Promise.all([
        page.waitForNavigation({ waitUntil: "load" }),
        page.locator("[data-analysis-form]").getByRole("button", { name: "Apply", exact: true }).click(),
      ]);
    }
    const selectedUnit = await scope.locator('option:not([value="all"])').first().getAttribute("value");
    await selectScope(selectedUnit);
    for (const section of ["governance", "management", "portfolio", "operation"]) {
      const url = `/manage/${section}/overview/`;
      const response = await page.goto(url);
      // Firefox may revalidate the cached overview and receive 304 Not Modified.
      expect([200, 304], url).toContain(response.status());
      await expect(page.getByRole("heading", { name: / · Overview$/, level: 1 })).toBeVisible();
      await expect(scope).toHaveValue(selectedUnit);
      const overviewLink = page.locator(`[data-navigation-section="${section}"] a`).first();
      const target = new URL(await overviewLink.getAttribute("href"), page.url());
      expect(target.pathname).toBe(url);
      expect(target.searchParams.get("scope_unit")).toBe(selectedUnit);
      await expect(page.locator(`[data-navigation-section="${section}"] a`).first()).toHaveAttribute("aria-current", "page");
      await expectNoDocumentOverflow(page);
      const link = page.locator("#content a[href]").first();
      await link.focus();
      await expect(link).toBeFocused();
    }
    await selectScope("all");
  }
});
