const { test, expect } = require("@playwright/test");
const { expectManagementHome, login } = require("./helpers");

for (const width of [320, 390, 768, 1024, 1440]) {
  test(`central de ajuda exige login e oferece índice acessível em ${width} px`, async ({ page }, testInfo) => {
    test.setTimeout(90000);
    await page.goto("/gestao/ajuda/");
    await expect(page).toHaveURL(/\/conta\/entrar\/\?next=/);
    await login(page, "iris.leitora");
    await expectManagementHome(page);

    await page.setViewportSize({ width, height: 900 });
    await page.goto("/gestao/tarefas/");
    const help = page.getByRole("link", { name: "Ajuda", exact: true });
    await expect(help).toBeVisible();
    const box = await help.boundingBox();
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    await help.focus();
    await expect(help).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\/gestao\/ajuda\/$/);
    await expect(page.getByRole("heading", { name: "Central de ajuda", exact: true })).toBeVisible();
    await expect(help).toHaveAttribute("aria-current", "page");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    if (testInfo.project.name === "chromium" && [390, 1440].includes(width)) {
      await page.screenshot({ path: testInfo.outputPath(`ajuda-${width}.png`) });
    }

    const index = page.getByRole("navigation", { name: "Índice dos fluxos" });
    for (const link of await index.getByRole("link").all()) {
      const target = await link.getAttribute("href");
      await link.focus();
      await page.keyboard.press("Enter");
      await expect(page.locator(target)).toBeFocused();
      await expect(page.locator(target)).toBeInViewport();
      const section = page.locator("section").filter({ has: page.locator(target) });
      await section.getByRole("link", { name: "Voltar ao índice", exact: true }).focus();
      await page.keyboard.press("Enter");
      await expect(page.locator("#indice")).toBeFocused();
    }
    await expect(page.locator(".help-center").getByRole("link", { name: "Abrir Integrações", exact: true })).toHaveCount(0);
    await expect(page.locator(".help-center").getByRole("link", { name: "Abrir Conformidade", exact: true })).toBeVisible();
  });
}

test("administrador acessa os atalhos autorizados da central", async ({ page }) => {
  await login(page, "admin.local");
  await page.getByRole("link", { name: "Ajuda", exact: true }).click();
  const guide = page.locator(".help-center");
  for (const name of ["Abrir Configurações", "Abrir Conformidade", "Abrir Integrações", "Abrir Tarefas", "Abrir Notificações"]) {
    const response = await page.request.get(await guide.getByRole("link", { name, exact: true }).getAttribute("href"));
    expect(response.status()).toBe(200);
  }
});
