const { expect, test } = require("@playwright/test");
const { submitAndWait, hrefTo, login } = require("./helpers");

for (const width of [1440, 390]) {
  test(`administrator selects modules and submenus at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await login(page, process.env.MODULE_SETTINGS_ADMIN || "operator.local");
    await page.goto("/manage/settings/modules/");
    await expect(page.getByRole("heading", { name: "Modules and menus", exact: true })).toBeVisible();
    const original = await page.locator("[data-module-key]").evaluateAll((inputs) =>
      inputs.filter((input) => input.checked).map((input) => input.value),
    );
    const checkbox = (key) => page.locator(`[data-module-key="${key}"]`);
    const openSection = async (key) => {
      const section = checkbox(key).locator("xpath=ancestor::details[1]");
      if (await section.getAttribute("open") === null) await section.locator(":scope > summary").click();
    };
    const save = async () => {
      const button = page.getByRole("button", { name: "Save", exact: true });
      if (await page.locator("[data-module-list]").isVisible()) {
        await button.click();
        const apply = page.getByRole("button", { name: "Apply module changes", exact: true });
        await submitAndWait(page, apply);
      } else {
        await submitAndWait(page, button);
      }
      await expect(page.getByText("Updated modules and menus.")).toBeVisible();
    };
    try {
      await page.getByRole("button", { name: "Enable all" }).click();
      await openSection("planning");
      await checkbox("planning-objectives").uncheck();
      await checkbox("planning").uncheck();
      await expect(checkbox("planning-cycles")).toBeChecked();
      await expect(checkbox("planning-cycles")).toBeDisabled();
      await expect(checkbox("planning-objectives")).not.toBeChecked();
      await expect(checkbox("planning-objectives")).toBeDisabled();
      await save();
      await expect(checkbox("planning-cycles")).toBeChecked();
      await expect(checkbox("planning-cycles")).toBeDisabled();
      await expect(checkbox("planning-objectives")).not.toBeChecked();

      const dimensions = await page.evaluate(() => ({
        available: document.documentElement.clientWidth,
        actual: document.documentElement.scrollWidth,
      }));
      expect(dimensions.actual).toBeLessThanOrEqual(dimensions.available + 1);
      await page.screenshot({ path: testInfo.outputPath(`module-settings-${width}.png`), fullPage: true });

      await openSection("planning");
      await checkbox("planning").check();
      await expect(checkbox("planning-cycles")).toBeEnabled();
      await expect(checkbox("planning-objectives")).not.toBeChecked();
      await openSection("services");
      await checkbox("services").uncheck();
      await openSection("compliance-programs");
      await checkbox("compliance-programs").uncheck();
      await checkbox("compliance-campaigns").uncheck();
      await save();
      expect((await page.request.get("/api/v1/portfolio/services/")).status()).toBe(403);
      expect((await page.goto("/manage/portfolio/services/")).status()).toBe(403);
      expect((await page.goto("/manage/management/compliance/assessments/")).status()).toBe(200);
      await expect(page.locator(`.sidebar a${hrefTo("/manage/portfolio/services/")}`)).toHaveCount(0);
      // The Compliance entry opens its dashboard; the remaining tabs stay in the module navigation.
      await expect(page.locator(`.sidebar a${hrefTo("/manage/management/compliance/")}`)).toHaveCount(1);
      await expect(page.locator(`.module-navigation a${hrefTo("/manage/management/compliance/assessments/")}`).first()).toBeAttached();
      await expect(page.locator(`.module-navigation a${hrefTo("/manage/management/compliance/campaigns/")}`)).toHaveCount(0);
      await expect(page.locator(width < 600 ? ".module-navigation-mobile" : ".module-navigation-desktop")).toBeVisible();
    } finally {
      await page.goto("/manage/settings/modules/");
      await page.locator("[data-module-key]").evaluateAll((inputs, selected) => {
        for (const input of inputs) input.checked = selected.includes(input.value);
        inputs[0].dispatchEvent(new Event("change", { bubbles: true }));
      }, original);
      await save();
    }
  });
}
