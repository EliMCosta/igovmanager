const { expect, test } = require("@playwright/test");
const { login } = require("./helpers");

for (const width of [1440, 390]) {
  test(`one planning list opens the consolidated plan at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    await login(page, "bruno.governanca");
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("/manage/management/strategy/");
    await expect(page.getByRole("heading", { name: "IT planning", exact: true })).toBeVisible();
    // The organization-wide cycle is listed without switching to an institutional tab.
    await expect(page.getByRole("navigation", { name: "Information coverage" })).toHaveCount(0);
    const size = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    expect(size[0]).toBeLessThanOrEqual(size[1] + 1);
    await page.screenshot({ path: `artifacts/tests/acceptance/planning-cycles-${width}.png`, fullPage: true });
    // Other cycles may list their plans first; this journey checks the consolidated plan.
    const plan = page.locator('main').getByRole('link', { name: /consolidat|consolidad/i }).first();
    await expect(plan).toBeVisible();
    await plan.click();
    await expect(page.getByText("Consolidated plan: strategy and tactics share this document and its period.", { exact: false })).toBeVisible();
    await expect(page.locator('[aria-label="Content of the plan"]')).toHaveCount(0);
    if (width < 600) await page.locator("#planning-phase").selectOption("plan");
    else await page.getByRole("navigation", { name: "Planning Phases" }).getByRole("link", { name: "Plan", exact: true }).click();
    await expect(page.locator('[aria-label="Content of the plan"] [aria-current="page"]')).toContainText("Strategy");
    expect((await page.goto("/manage/management/planning/")).status()).toBe(404);
    expect(errors).toEqual([]);
  });
}


test("planning navigation uses the English group and workspace labels", async ({ page }) => {
  await login(page, "bruno.governanca");
  await page.goto("/manage/management/strategy/");
  async function language(code) {
    await page.locator("[data-preferences] summary").click();
    await page.locator("#language-select").selectOption(code);
    await page.locator(".language-selector button[type=submit]").click();
    await expect(page.locator("html")).toHaveAttribute("lang", code);
  }
  await language("en");
  await expect(page.getByRole("heading", {name: "IT planning", exact: true})).toBeVisible();
  await expect(page.locator(".sidebar-label", {hasText: "Governance"})).toBeVisible();
  await page.screenshot({path: "artifacts/tests/acceptance/planning-cycles-en.png", fullPage: true});
});
