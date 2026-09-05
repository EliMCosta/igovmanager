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
    ["/gestao/conformidade/", "Conformidade"],
    [
      "/gestao/conformidade/controles-efetivos/",
      "Controles efetivos",
    ],
    [
      "/gestao/conformidade/acompanhamento/",
      "Achados e diligências em aberto",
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
    ["/gestao/conformidade/relatorios/", "Exportações de conformidade"],
  ];

  for (const [url, heading] of destinations) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
    await expect(page.locator(".module-navigation-desktop")).toBeVisible();
  }

  const localNavigation = page.locator(".module-navigation-desktop");
  for (const label of [
    "Visão geral",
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
  await expect(page.getByLabel("Estado")).toBeVisible();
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

  const assurance = await page.goto("/gestao/conformidade/");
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
    if (width === 390) {
      await expect(page.locator(".module-navigation-mobile summary")).toContainText("Achados");
    } else {
      const complianceNavigation = page.locator(".module-navigation-desktop");
      await expect(complianceNavigation).toBeVisible();
      await expect(
        complianceNavigation.getByRole("link", { name: "Achados", exact: true }),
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
    await page.goto("/gestao/conformidade/");
    await expectNoDocumentOverflow(page);
    await expect(
      page.getByRole("heading", { name: "Conformidade", exact: true }),
    ).toBeVisible();
    const metricLinks = page.locator(".metric-card a");
    expect(await metricLinks.count()).toBeGreaterThan(8);
    const metricValue = page.locator(".metric-value-link").first();
    const metricDetail = page.locator(".metric-card small a").first();
    await expect(metricValue).toHaveCSS("color", "rgb(23, 37, 35)");
    await expect(metricValue).toHaveCSS("text-decoration-line", "none");
    await expect(metricDetail).toHaveCSS("text-decoration-line", "none");
    await metricValue.hover();
    await expect(metricValue).toHaveCSS("text-decoration-line", "underline");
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
