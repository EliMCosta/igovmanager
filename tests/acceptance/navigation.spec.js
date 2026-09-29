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
    await expect(page.getByRole("heading", { name: "Configurações", exact: true })).toBeVisible();
    const sidebar = page.locator(".sidebar");
    if (width < 768) await page.getByRole("button", { name: "Abrir menu", exact: true }).click();
    const sections = sidebar.getByRole("navigation", { name: "Seções da gestão" });
    await expect(sections.getByRole("link")).toHaveText(["Configurações", "Tarefas"]);
    await expect(sections.locator('[aria-current="page"]')).toHaveText("Configurações");
    await expect(sidebar.locator(".sidebar-section")).toHaveCount(0);
    await expect(sidebar.locator(".sidebar-settings")).toHaveCount(0);
    await expectNoDocumentOverflow(page);
    await page.screenshot({
      path: testInfo.outputPath("admin-settings.png"), fullPage: width >= 768, animations: "disabled",
    });
    await sections.getByRole("link", { name: "Tarefas", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Tarefas", exact: true })).toBeVisible();
    await page.goto("/manage/settings/users/");
    if (width < 768) await page.getByRole("button", { name: "Abrir menu", exact: true }).click();
    await expect(sections.locator('[aria-current="location"]')).toHaveText("Configurações");
  });
}

test("compliance connects first-line and second-line work lists", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  const destinations = [
    [
      "/manage/management/compliance/effective-controls/",
      "Controles efetivos",
    ],
    [
      "/manage/management/compliance/tracking/",
      "Pendências de conformidade",
    ],
    ["/manage/management/compliance/programs/", "Programas de conformidade"],
    ["/manage/management/compliance/campaigns/", "Campanhas"],
    ["/manage/management/compliance/assessments/", "Avaliações de controles"],
    ["/manage/management/compliance/evidence/", "Evidências"],
    ["/manage/management/compliance/external-audits/", "Auditorias externas"],
    [
      "/manage/management/compliance/audit-reports/",
      "Relatórios de auditoria independente",
    ],
    ["/manage/management/compliance/findings/", "Achados, respostas e providências"],
  ];

  for (const [url, heading] of destinations) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: new RegExp(`^${heading}`) })).toBeVisible();
    await expect(page.locator(".module-navigation-desktop")).toBeVisible();
  }

  const localNavigation = page.locator(".module-navigation-desktop");
  for (const label of [
    "Programas",
    "Avaliação de controle",
    "Auditoria",
    "Resultados",
  ]) {
    await expect(localNavigation.getByRole("link", { name: label, exact: true })).toHaveCount(1);
  }
  await expectOneCurrentPerNavigation(
    page,
    ".module-navigation-desktop nav:visible",
  );
  await expect(localNavigation.getByRole("link", { name: "Exportações", exact: true })).toHaveCount(0);

  await page.goto("/manage/management/compliance/findings/");
  const internalFindings = page.locator('section[aria-labelledby="internal-findings-title"]');
  const externalFindings = page.locator('section[aria-labelledby="external-findings-title"]');
  await expect(internalFindings).toBeVisible();
  await expect(externalFindings).toBeVisible();
  await expect(internalFindings.locator('tbody a[href*="/findings/"]').first()).toBeVisible();
  await expect(externalFindings.locator('tbody a[href*="/findings/"]').first()).toBeVisible();
  await expect(
    internalFindings.getByText("Registrar achado externo", { exact: true }),
  ).toHaveCount(0);
  await expect(
    externalFindings.getByText("Registrar achado externo", { exact: true }),
  ).toBeVisible();
});

for (const width of [1440, 390]) {
  test(`exports and reports combine contracts and compliance at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await login(page, "operator.local");
    await page.goto("/manage/operation/exports/");
    const sidebar = page.locator(".sidebar");
    await expect(sidebar.locator("details[open] > summary")).toHaveText("Operação");
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Exportações e relatórios");

    const navigation = page.locator(
      width < 768 ? ".module-navigation-mobile" : ".module-navigation-desktop",
    );
    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Contratos");
    await navigation.getByRole("link", { name: "Conformidade", exact: true }).click();
    await expect(page).toHaveURL(/\/manage\/management\/compliance\/reports\/$/);
    await expect(page.getByRole("heading", { name: "Exportações e relatórios", exact: true })).toBeVisible();
    await expect(page.locator(".management-breadcrumbs")).toContainText("Operação");
    await expect(page.locator(".management-breadcrumbs")).not.toContainText("Resultados");
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Exportações e relatórios");
    await expectNoDocumentOverflow(page);

    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Conformidade");
    const creationMenu = page.locator(".creation-menu");
    if (await creationMenu.count()) await creationMenu.locator("summary").click();
    await page.locator('#content a[href*="/reports/create/"]').first().click();
    await expect(page.getByRole("heading", { name: "Exportar resultados de conformidade" })).toBeVisible();
    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Conformidade");
    await page.getByRole("link", { name: "Cancelar", exact: true }).click();
    await expect(page).toHaveURL(/\/manage\/management\/compliance\/reports\/$/);
    if (width < 768) await navigation.locator("summary").click();
    await navigation.getByRole("link", { name: "Contratos", exact: true }).click();
    await expect(page).toHaveURL(/\/manage\/operation\/exports\/$/);
    await expect(page.getByRole("heading", { name: "Exportações e relatórios", exact: true })).toBeVisible();
    await expectNoDocumentOverflow(page);
  });
}

test("planning provides local navigation and six workspace areas", async ({
  page,
}) => {
  await login(page, "bruno.governanca");
  await page.goto("/manage/management/strategy/");
  const localNavigation = page.locator(".module-navigation-desktop");
  await expect(localNavigation.getByRole("link", { name: "Ciclos e planos" })).toBeVisible();
  await expect(
    localNavigation.getByRole("link", { name: "Objetivos estratégicos de TI" }),
  ).toBeVisible();

  await page.getByRole("link", { name: /ACE-PLAN-2026/ }).first().click();
  const phases = page.getByRole("navigation", { name: "Fases do planejamento" });
  await expect(phases.getByRole("link")).toHaveCount(6);
  await expect(phases.locator('[aria-current="page"]')).toHaveCount(1);
  await phases.getByRole("link", { name: "Plano", exact: true }).click();
  await expect(phases.locator('[aria-current="page"]')).toHaveText("Plano");
  await expect(
    page.locator('a[href*="/manage/management/strategy/ict-objectives/"]').first(),
  ).toBeVisible();
});

test("inspectors and editors enter the consolidated lists directly", async ({
  page,
}) => {
  await login(page, "fabio.fiscal");
  let response = await page.goto("/manage/portfolio/contracts/performance-reviews/");
  expect(response.status()).toBe(200);
  await expect(page.getByLabel("Minha atuação")).toBeChecked();
  if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
  await expect(page.getByLabel("Situação")).toBeVisible();
  await expect(page.getByLabel("Unidade", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Contrato", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Mês de referência")).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Revisões contratuais",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");

  await resetSession(page);
  await login(page, "gina.editorial");
  response = await page.goto("/manage/operation/publications/prepare/");
  expect(response.status()).toBe(200);
  await expect(page.getByLabel("Tipo", { exact: true }).locator("option")).toHaveCount(9);
  if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
  await expect(page.getByLabel("Unidade", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /^(Pronto|Atualizar rascunho)$/ }).first()).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Preparar conteúdo",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");
});

test("independent auditors inspect traceability and compliance without operational actions", async ({
  page,
}) => {
  await login(page, "hugo.auditor");
  for (const [url, heading] of [
    ["/manage/operation/queue/", "Fila de processamento"],
    ["/manage/settings/integrations/", "Integrações GLPI"],
    ["/manage/operation/audit/", "Trilha de auditoria"],
  ]) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: new RegExp(`^${heading}`) })).toBeVisible();
  }

  const assurance = await page.goto("/manage/management/overview/");
  expect(assurance.status()).toBe(200);
  await expect(page.getByRole("link", { name: "Novo programa", exact: true })).toHaveCount(0);
});

test("viewers receive no mutation actions", async ({ page }) => {
  await login(page, "iris.leitora");
  await page.goto("/manage/portfolio/services/");
  await expect(page.getByRole("link", { name: "Novo serviço" })).toHaveCount(0);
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
    await expect(
      page.locator(".module-navigation").getByRole("link", { name: "Achados", exact: true }),
    ).toHaveCount(0);
    if (width === 390) {
      await expect(page.locator(".module-navigation-mobile summary")).toHaveText("Conformidade: Resultados");
      await page.locator(".module-navigation-mobile summary").click();
      await expect(page.locator('.module-navigation-mobile [aria-current="page"]')).toHaveText("Resultados");
    } else {
      const complianceNavigation = page.locator(".module-navigation-desktop");
      await expect(complianceNavigation).toBeVisible();
      await expect(
        complianceNavigation.getByRole("link", { name: "Resultados", exact: true }),
      ).toHaveAttribute("aria-current", "page");
    }

    await page.goto(cycleUrl);
    await expectNoDocumentOverflow(page);
    if (width === 390) {
      await expect(page.getByLabel("Fase do planejamento")).toBeVisible();
      await expect(page.getByRole("navigation", { name: "Fases do planejamento" })).toBeHidden();
    } else {
      const phases = page.getByRole("navigation", { name: "Fases do planejamento" });
      await expect(phases).toBeVisible();
      await expect(phases.locator('[aria-current="page"]')).toHaveCount(1);
      await expect(page.getByLabel("Fase do planejamento")).toBeHidden();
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
      page.getByRole("heading", { name: "Visão geral", exact: true }),
    ).toBeVisible();
    const metricLinks = page.locator(".metric-card a");
    expect(await metricLinks.count()).toBeGreaterThan(8);
    const metricValue = page.locator(".metric-value-link").first();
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
      page.getByRole("heading", { name: "Controles efetivos", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Filtro aplicado:", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: "Limpar filtro" }).first().focus();
    await expect(
      page.getByRole("link", { name: "Limpar filtro" }).first(),
    ).toBeFocused();

    await page.goto("/manage/management/compliance/tracking/");
    await expectNoDocumentOverflow(page);
    if (await page.locator("details.filter-options:not([open]) > summary").count()) await page.locator("details.filter-options:not([open]) > summary").click();
    await expect(page.getByLabel("Tipo", { exact: true })).toBeVisible();
    await expect(page.getByLabel("Prazo")).toBeVisible();
  }

  const inventory = await page.goto(
    "/manage/management/topology/inventory/?type=relations",
  );
  expect(inventory.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Inventário de topologia", exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Tipo", { exact: true })).toHaveValue("relations");
});

test("each group has an overview and preserves the selected unit", async ({ page }) => {
  await login(page, "carla.conformidade");
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/manage/governance/overview/");
    const scope = page.getByLabel("Unidade analisada", { exact: true });
    const selectedUnit = await scope.locator("option").nth(1).getAttribute("value");
    await Promise.all([page.waitForNavigation({ waitUntil: "load" }), scope.selectOption(selectedUnit)]);
    for (const section of ["governance", "management", "portfolio", "operation"]) {
      const url = `/manage/${section}/overview/`;
      const response = await page.goto(url);
      expect(response.status()).toBe(200);
      await expect(page.getByRole("heading", { name: "Visão geral", exact: true })).toBeVisible();
      await expect(scope).toHaveValue(selectedUnit);
      await expect(page.locator(`[data-navigation-section="${section}"] a`).first()).toHaveAttribute("href", url);
      await expect(page.locator(`[data-navigation-section="${section}"] a`).first()).toHaveAttribute("aria-current", "page");
      await expectNoDocumentOverflow(page);
      const link = page.locator("#content a[href]").first();
      await link.focus();
      await expect(link).toBeFocused();
    }
    await Promise.all([page.waitForNavigation({ waitUntil: "load" }), scope.selectOption("")]);
  }
});
