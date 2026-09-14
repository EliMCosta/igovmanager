const { test, expect } = require("@playwright/test");
const { expectManagementHome, login } = require("./helpers");

for (const width of [320, 390, 768, 1024, 1440]) {
  test(`help center requires login and provides an accessible index at ${width}px`, async ({ page }, testInfo) => {
    test.setTimeout(90000);
    await page.goto("/management/help/");
    await expect(page).toHaveURL(/\/account\/login\/\?next=/);
    await login(page, "iris.leitora");
    await expectManagementHome(page);

    await page.setViewportSize({ width, height: 900 });
    await page.goto("/management/tasks/");
    const help = page.getByRole("link", { name: "Ajuda", exact: true });
    await expect(help).toBeVisible();
    const box = await help.boundingBox();
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    await help.focus();
    await expect(help).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\/management\/help\/$/);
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
      await expect(page.locator("#index")).toBeFocused();
    }
    await expect(page.locator(".help-center").getByRole("link", { name: "Abrir Integrações", exact: true })).toHaveCount(0);
    await expect(page.locator(".help-center").getByRole("link", { name: "Abrir Conformidade", exact: true })).toBeVisible();
  });
}

test("administrators can use authorized help center shortcuts", async ({ page }) => {
  await login(page, "admin.local");
  await page.getByRole("link", { name: "Ajuda", exact: true }).click();
  const guide = page.locator(".help-center");
  await expect(guide.getByRole("link", { name: "Abrir Conformidade", exact: true })).toHaveCount(0);
  for (const name of ["Abrir Configurações", "Abrir Integrações", "Abrir Tarefas", "Abrir Notificações"]) {
    const response = await page.request.get(await guide.getByRole("link", { name, exact: true }).getAttribute("href"));
    expect(response.status()).toBe(200);
  }
});
