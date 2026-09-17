const { expect, test } = require("@playwright/test");
const { login } = require("./helpers");

for (const width of [1440, 390]) {
  test(`strategy and tactics share consolidated history at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    await login(page, "bruno.governanca");
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("/manage/governance/strategy/");
    await expect(page.getByRole("heading", { name: "Estratégia de TI", exact: true })).toBeVisible();
    const plan = page.locator('main h2 a[href*="/governance/strategy/plans/"]').first();
    await expect(plan).toBeVisible();
    await plan.click();
    await expect(page.getByText("Plano consolidado: estratégia e tática compartilham este documento e sua vigência.", { exact: false })).toBeVisible();
    const strategyURL = page.url();
    const switchView = page.locator('main a[href*="/management/planning/plans/"]').first();
    await switchView.focus();
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/management\/planning\/plans\//);
    const tacticalURL = page.url();
    expect(new URL(strategyURL).pathname.split("/").at(-2)).toBe(new URL(tacticalURL).pathname.split("/").at(-2));
    await expect(page.locator('[aria-label="Conteúdo do plano"]')).toHaveCount(0);
    if (width < 600) await page.locator("#planning-phase").selectOption("plan");
    else await page.getByRole("navigation", { name: "Fases do planejamento" }).getByRole("link", { name: "Plano", exact: true }).click();
    await expect(page.locator('[aria-label="Conteúdo do plano"] [aria-current="page"]')).toContainText("Metas e ações");
    await page.goto("/manage/management/planning/");
    await expect(page.getByRole("heading", { name: "Planejamento tático", exact: true })).toBeVisible();
    const size = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    expect(size[0]).toBeLessThanOrEqual(size[1] + 1);
    await page.screenshot({ path: `artifacts/tests/acceptance/planning-tactical-${width}.png`, fullPage: true });
    expect(errors).toEqual([]);
  });
}


test("planning navigation uses the English group and workspace labels", async ({ page }) => {
  await login(page, "bruno.governanca");
  await page.goto("/manage/governance/strategy/");
  async function language(code) {
    await page.locator("[data-preferences] summary").click();
    await page.locator("#language-select").selectOption(code);
    await page.locator(".language-selector button[type=submit]").click();
    await expect(page.locator("html")).toHaveAttribute("lang", code);
  }
  try {
    await language("en");
    await expect(page.getByRole("heading", {name: "IT strategy", exact: true})).toBeVisible();
    await expect(page.locator(".sidebar-label", {hasText: "Governance & Strategy"})).toBeVisible();
    await page.goto("/manage/management/planning/");
    await expect(page.getByRole("heading", {name: "Tactical planning", exact: true})).toBeVisible();
    await page.screenshot({path: "artifacts/tests/acceptance/planning-tactical-en.png", fullPage: true});
  } finally {
    await language("pt-br");
  }
});
