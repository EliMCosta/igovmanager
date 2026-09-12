const { expect, test } = require("@playwright/test");

const { login } = require("./helpers");

test("portal público apresenta os snapshots conectados", async ({ page }) => {
  await page.goto("/");
  await expect(
    page.getByRole("navigation", { name: "Navegação principal" }),
  ).toBeVisible();

  expect(await page.locator('.public-navigation-list').evaluate(
    element => getComputedStyle(element).listStyleType,
  )).toBe('none');
  const introduction = await page.locator('.public-introduction-content').boundingBox();
  const summary = await page.locator('.public-summary').boundingBox();
  expect(summary.x).toBeGreaterThan(introduction.x + introduction.width);

  const pages = [
    ["/servicos/", "Portal de Serviços ao Cidadão"],
    ["/processos/", "Gerenciar Operações de TIC"],
    ["/fornecedores/", "[ACE] Nuvem Pública S.A."],
    ["/contratos/", "ACE-001"],
    ["/documentos-direcionadores/", "Política de Segurança e Resiliência Digital"],
    ["/documentos-direcionadores/", "Plano Estratégico Institucional 2026–2029"],
  ];
  for (const [url, content] of pages) {
    const response = await page.goto(url);
    expect(response.status()).toBe(200);
    await expect(
      page.getByText(content, { exact: false }).first(),
    ).toBeVisible();
  }
});

test("download CSV público contém somente o snapshot publicado", async ({
  request,
}) => {
  const response = await request.get("/contratos-publicados.csv");
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toContain("text/csv");
  expect(await response.text()).toContain("ACE-001");
});

test("Nginx armazena respostas públicas e ignora cache autenticado", async ({
  page,
  request,
}) => {
  const url = `/?acceptance-cache=${Date.now()}`;
  const first = await request.get(url);
  const second = await request.get(url);
  expect(first.status()).toBe(200);
  expect(first.headers()["x-cache-status"]).toBe("MISS");
  expect(second.headers()["x-cache-status"]).toBe("HIT");

  await login(page, "admin.local");
  const authenticated = await page.goto(url);
  expect(authenticated.status()).toBe(200);
  expect(authenticated.headers()["x-cache-status"]).toBe("BYPASS");
});

test("indicadores não são acessíveis no portal público", async ({ page, request }) => {
  await page.goto("/");
  await expect(page.locator('a[href^="/indicadores/"]')).toHaveCount(0);
  for (const url of ["/indicadores/", "/indicadores/indicador-publicado/"]) {
    expect((await request.get(url)).status()).toBe(404);
  }
});
