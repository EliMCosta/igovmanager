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

test("conformidade conecta todas as listas do trabalho de primeira e segunda linhas", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  const destinations = [
    [
      "/gestao/conformidade/controles-efetivos/",
      "Controles efetivos",
    ],
    [
      "/gestao/conformidade/acompanhamento/",
      "Pendências de conformidade",
    ],
    ["/gestao/conformidade/programas/", "Programas de conformidade"],
    ["/gestao/conformidade/campanhas/", "Campanhas"],
    ["/gestao/conformidade/avaliacoes/", "Avaliações de controles"],
    ["/gestao/conformidade/evidencias/", "Evidências"],
    ["/gestao/conformidade/auditorias-externas/", "Auditorias externas"],
    [
      "/gestao/conformidade/relatorios-auditoria/",
      "Relatórios de auditoria independente",
    ],
    ["/gestao/conformidade/achados/", "Achados, respostas e providências"],
  ];

  for (const [url, heading] of destinations) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
    await expect(page.locator(".module-navigation-desktop")).toBeVisible();
  }

  const localNavigation = page.locator(".module-navigation-desktop");
  for (const label of [
    "Programas",
    "Avaliação de controles",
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

  await page.goto("/gestao/conformidade/achados/");
  const internalFindings = page.getByRole("region", { name: /Achados internos/ });
  const externalFindings = page.getByRole("region", { name: /Achados externos/ });
  await expect(internalFindings).toBeVisible();
  await expect(externalFindings).toBeVisible();
  await expect(internalFindings.locator('tbody a[href*="/achados/"]').first()).toBeVisible();
  await expect(externalFindings.locator('tbody a[href*="/achados/"]').first()).toBeVisible();
  await expect(
    internalFindings.getByText("Registrar achado externo", { exact: true }),
  ).toHaveCount(0);
  await expect(
    externalFindings.getByText("Registrar achado externo", { exact: true }),
  ).toBeVisible();
});

for (const width of [1440, 390]) {
  test(`exportações e relatórios reúne contratos e conformidade em ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await login(page, "carla.conformidade");
    await page.goto("/gestao/exportacoes/");
    const sidebar = page.locator(".sidebar");
    await expect(sidebar.locator("details[open] > summary")).toHaveText("Operação");
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Exportações e relatórios");

    const navigation = page.locator(
      width < 768 ? ".module-navigation-mobile" : ".module-navigation-desktop",
    );
    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Contratos");
    await navigation.getByRole("link", { name: "Conformidade", exact: true }).click();
    await expect(page).toHaveURL(/\/gestao\/conformidade\/relatorios\/$/);
    await expect(page.getByRole("heading", { name: "Exportações e relatórios", exact: true })).toBeVisible();
    await expect(page.locator(".management-breadcrumbs")).toContainText("Operação");
    await expect(page.locator(".management-breadcrumbs")).not.toContainText("Resultados");
    await expect(sidebar.locator('[aria-current="page"]')).toHaveText("Exportações e relatórios");
    await expectNoDocumentOverflow(page);

    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Conformidade");
    const creationMenu = page.locator(".creation-menu");
    if (await creationMenu.count()) await creationMenu.locator("summary").click();
    await page.locator('#conteudo a[href*="/relatorios/novo/"]').first().click();
    await expect(page.getByRole("heading", { name: "Exportar resultados de conformidade" })).toBeVisible();
    if (width < 768) await navigation.locator("summary").click();
    await expect(navigation.locator('[aria-current="page"]')).toHaveText("Conformidade");
    await page.getByRole("link", { name: "Cancelar", exact: true }).click();
    await expect(page).toHaveURL(/\/gestao\/conformidade\/relatorios\/$/);
    if (width < 768) await navigation.locator("summary").click();
    await navigation.getByRole("link", { name: "Contratos", exact: true }).click();
    await expect(page).toHaveURL(/\/gestao\/exportacoes\/$/);
    await expect(page.getByRole("heading", { name: "Exportações e relatórios", exact: true })).toBeVisible();
    await expectNoDocumentOverflow(page);
  });
}

test("planejamento oferece entrada local e seis áreas do planejamento", async ({
  page,
}) => {
  await login(page, "bruno.governanca");
  await page.goto("/gestao/governanca/planejamento/");
  const localNavigation = page.locator(".module-navigation-desktop");
  await expect(localNavigation.getByRole("link", { name: "Ciclos e planos" })).toBeVisible();
  await expect(
    localNavigation.getByRole("link", { name: "Objetivos Estratégicos de TIC" }),
  ).toBeVisible();

  await page.getByRole("link", { name: /ACE-PETIPDTI-2026/ }).first().click();
  const phases = page.getByRole("navigation", { name: "Fases do planejamento" });
  await expect(phases.getByRole("link")).toHaveCount(6);
  await expect(phases.locator('[aria-current="page"]')).toHaveCount(1);
  await phases.getByRole("link", { name: "Plano", exact: true }).click();
  await expect(phases.locator('[aria-current="page"]')).toHaveText("Plano");
  await expect(
    page.locator('a[href*="/gestao/governanca/planejamento/objetivos-tic/"]').first(),
  ).toBeVisible();
});

test("fiscal e editor entram diretamente nas novas listas consolidadas", async ({
  page,
}) => {
  await login(page, "fabio.fiscal");
  let response = await page.goto("/gestao/contratos/fiscalizacoes/");
  expect(response.status()).toBe(200);
  await expect(page.getByLabel("Minha atuação")).toBeChecked();
  await expect(page.getByLabel("Situação")).toBeVisible();
  await expect(page.getByLabel("Unidade", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Contrato", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Mês de referência")).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Fiscalizações",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");

  await resetSession(page);
  await login(page, "gina.editorial");
  response = await page.goto("/gestao/publicacoes/preparar/");
  expect(response.status()).toBe(200);
  await expect(page.getByLabel("Tipo").locator("option")).toHaveCount(9);
  await expect(page.getByLabel("Unidade", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Preparar$/ }).first()).toBeVisible();
  await expect(
    page.locator(".module-navigation-desktop").getByRole("link", {
      name: "Preparar conteúdo",
      exact: true,
    }),
  ).toHaveAttribute("aria-current", "page");
});

test("auditor independente consulta rastreabilidade e conformidade sem ações operacionais", async ({
  page,
}) => {
  await login(page, "hugo.auditor");
  for (const [url, heading] of [
    ["/gestao/fila/", "Fila de processamento"],
    ["/gestao/configuracoes/integracoes/", "Integrações GLPI"],
    ["/gestao/auditoria/", "Trilha de auditoria"],
  ]) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
  }

  const assurance = await page.goto("/gestao/?tab=compliance");
  expect(assurance.status()).toBe(200);
  await expect(page.getByRole("link", { name: "Novo programa", exact: true })).toHaveCount(0);
});

test("leitor não recebe ações de mutação", async ({ page }) => {
  await login(page, "iris.leitora");
  await page.goto("/gestao/servicos/");
  await expect(page.getByRole("link", { name: "Novo serviço" })).toHaveCount(0);
});

test("navegação local e fases permanecem acessíveis em 390, 768 e 1440 px", async ({
  page,
}) => {
  await login(page, "admin.local");
  await page.goto("/gestao/governanca/planejamento/");
  const cycleUrl = await page
    .getByRole("link", { name: /ACE-PETIPDTI-2026/ })
    .first()
    .getAttribute("href");
  expect(cycleUrl).toBeTruthy();

  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/gestao/conformidade/campanhas/");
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

    await page.goto("/gestao/conformidade/achados/");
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

test("drill-downs dos painéis são focáveis e responsivos", async ({ page }) => {
  await login(page, "admin.local");

  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/gestao/?tab=compliance");
    await expectNoDocumentOverflow(page);
    await expect(
      page.getByRole("heading", { name: "Visão geral", exact: true }),
    ).toBeVisible();
    const metricLinks = page.locator(".metric-card a");
    expect(await metricLinks.count()).toBeGreaterThan(8);
    const metricValue = page.locator(".metric-value-link").first();
    const metricDetail = page.locator(".metric-card small a").first();
    await expect(metricValue).toHaveCSS("color", "rgb(23, 37, 35)");
    await expect(metricValue).toHaveCSS("text-decoration-line", "none");
    await expect(metricDetail).toHaveCSS("text-decoration-line", "none");
    await metricValue.hover();
    await expect(metricValue).toHaveCSS("text-decoration-line", "none");
    await metricLinks.first().focus();
    await expect(metricLinks.first()).toBeFocused();

    await page.goto(
      "/gestao/conformidade/controles-efetivos/?issue=no-test",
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

    await page.goto("/gestao/conformidade/acompanhamento/");
    await expectNoDocumentOverflow(page);
    await expect(page.getByLabel("Tipo")).toBeVisible();
    await expect(page.getByLabel("Prazo")).toBeVisible();
  }

  const inventory = await page.goto(
    "/gestao/topologia/inventario/?type=relations",
  );
  expect(inventory.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Inventário de topologia", exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Tipo")).toHaveValue("relations");
});

test("visão geral organiza assuntos em abas e preserva a unidade", async ({ page }) => {
  await login(page, "carla.conformidade");
  const tabs = [
    ["summary", "Resumo executivo", "Prioridades do escopo"],
    ["planning", "Planejamento", "Planejamento de TIC e PDCA"],
    ["risks-contracts", "Riscos e contratos", "Matriz de riscos"],
    ["compliance", "Conformidade", "Resultados por MCR/DSR"],
  ];
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/gestao/");
    for (const [key, label, heading] of tabs) {
      const navigation = page.getByRole("navigation", { name: "Abas da Visão geral" });
      const link = navigation.getByRole("link", { name: label, exact: true });
      await link.focus();
      await expect(link).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(page).toHaveURL(new RegExp(`\\?tab=${key}$`));
      await expect(navigation.locator('[aria-current="page"]')).toHaveText(label);
      await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
      await expect(page.getByRole("heading", { name: "Visão geral", exact: true })).toBeVisible();
      await expectNoDocumentOverflow(page);
    }
    const scope = page.getByLabel("Unidade analisada", { exact: true });
    const selectedUnit = await scope.locator("option").nth(1).getAttribute("value");
    await scope.selectOption(selectedUnit);
    await expect(page).toHaveURL(/\?tab=compliance$/);
    await page.reload();
    await expect(scope).toHaveValue(selectedUnit);
    await page.getByRole("navigation", { name: "Abas da Visão geral" })
      .getByRole("link", { name: "Planejamento", exact: true }).click();
    await expect(scope).toHaveValue(selectedUnit);
    await page.goBack();
    await expect(page).toHaveURL(/\?tab=compliance$/);
    await expect(scope).toHaveValue(selectedUnit);
    await scope.selectOption("");
  }
  const sidebar = page.locator("#managementSidebar");
  await sidebar.locator("summary").filter({ hasText: /^Gestão$/ }).click();
  const complianceEntry = sidebar.getByRole("link", { name: "Conformidade", exact: true });
  await expect(complianceEntry).toHaveAttribute("href", "/gestao/conformidade/programas/");
  await complianceEntry.click();
  await expect(page).toHaveURL(/\/gestao\/conformidade\/programas\/$/);
  await expect(page.locator(".module-navigation").getByRole("link", { name: "Visão geral", exact: true })).toHaveCount(0);
  const removed = await page.goto("/gestao/conformidade/");
  expect(removed.status()).toBe(404);
});
