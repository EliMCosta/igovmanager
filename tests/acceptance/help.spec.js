const { test, expect } = require("@playwright/test");
const { expectPage, login } = require("./helpers");

for (const width of [320, 390, 768, 1024, 1440]) {
  test(`help center requires login and provides an accessible index at ${width}px`, async ({ page }, testInfo) => {
    test.setTimeout(90000);
    await page.goto("/manage/help/");
    await expect(page).toHaveURL(/\/account\/login\/\?next=/);
    await login(page, "iris.leitora");
    // A reader with no tasks starts at the first overview it can read.
    await expectPage(page, "/manage/governance/overview/");
    await expect(page.getByRole("heading", { name: "Governance · Overview", exact: true })).toBeVisible();

    await page.setViewportSize({ width, height: 900 });
    await page.goto("/manage/tasks/");
    const help = page.getByRole("link", { name: "Help for this page", exact: true });
    await expect(help).toBeVisible();
    // Read the rendered dimensions directly, without rounding two viewport coordinates separately.
    const box = await help.evaluate(element => {
      const { width, height } = element.getBoundingClientRect();
      return { width, height };
    });
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    await help.focus();
    await expect(help).toBeFocused();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Help for this page" });
    await expect(dialog).toBeVisible();
    await dialog.getByRole("link", { name: "Open the step-by-step guide", exact: true }).click();
    await expectPage(page, "/manage/help/");
    await expect(page.getByRole("heading", { name: "Help Center", exact: true })).toBeVisible();
    await expect(help).toHaveAttribute("aria-current", "page");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    if (testInfo.project.name === "chromium" && [390, 1440].includes(width)) {
      await page.screenshot({ path: testInfo.outputPath(`help-${width}.png`) });
    }

    const subjects = page.locator(".help-center > section[aria-labelledby] > details");
    await expect(subjects).toHaveCount(22);
    await expect(subjects.first()).not.toHaveAttribute("open", "");
    await subjects.first().locator("summary").focus();
    await page.keyboard.press("Enter");
    await expect(subjects.first()).toHaveAttribute("open", "");
    await subjects.first().getByRole("link", { name: "Back to index", exact: true }).focus();
    await page.keyboard.press("Enter");
    await expect(page.locator("#index")).toBeFocused();
    const filter = page.locator("[data-help-filter]");
    await filter.fill("no-such-help-subject-987654");
    await expect(page.locator("[data-help-empty]")).toBeVisible();
    await filter.fill("");
    await page.goto("/manage/help/#compliance");
    await expect(page.locator("#compliance").locator("xpath=ancestor::details")).toHaveAttribute("open", "");
    await expect(page.locator(".help-center").getByRole("link", { name: "Open integrations", exact: true, includeHidden: true })).toHaveCount(0);
    await expect(page.locator(".help-center").getByRole("link", { name: "Open compliance", exact: true })).toBeVisible();
  });
}

test("administrators can use authorized help center shortcuts", async ({ page }) => {
  await login(page, "admin.local");
  await page.goto("/manage/help/");
  const guide = page.locator(".help-center");
  await expect(guide.getByRole("link", { name: "Open compliance", exact: true, includeHidden: true })).toHaveCount(0);
  for (const name of ["Open settings", "Open integrations", "Open tasks", "Open notifications"]) {
    const response = await page.request.get(await guide.getByRole("link", { name, exact: true, includeHidden: true }).getAttribute("href"));
    expect(response.status()).toBe(200);
  }
});
