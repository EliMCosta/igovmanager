const { test, expect } = require("@playwright/test");
const { PASSWORD } = require("./helpers");

for (const language of ["en", "pt-br", "es"]) {
  test(`English paths remain canonical with the ${language} interface`, async ({ browser, baseURL }, testInfo) => {
    const context = await browser.newContext({ baseURL, locale: "en-US" });
    const page = await context.newPage();
    try {
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.goto("/account/login/");
      // Set the anonymous cookie before login without changing account preferences.
      await page.locator("details").filter({ has: page.locator("#language-select") }).locator("summary").click();
      await page.locator("#language-select").selectOption(language);
      await page.locator(".language-selector button[type=submit]").click();
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page).toHaveURL(/\/account\/login\/$/);

      await page.locator("[name=username]").fill("admin.local");
      await page.locator("[name=password]").fill(PASSWORD);
      await page.locator(".login-card button[type=submit]").click();
      await expect(page).toHaveURL(/\/management\/$/);
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page.locator('a[href="/management/settings/"]').first()).toBeAttached();
      expect(await page.locator('a[href^="/gestao/"], form[action^="/conta/"]').count()).toBe(0);
      if (language === "en") {
        await expect(page.locator("main")).not.toContainText("vencida(s)");
        await expect(page.locator("main")).not.toContainText("impedido(s)");
      }
      await page.screenshot({ path: testInfo.outputPath(`management-${language}.png`), fullPage: true });

      const health = await page.request.get("/account/ready/");
      expect(health.status()).toBe(200);
      expect((await health.json()).status).toBe("ok");
      expect((await page.request.get("/conta/pronto/")).status()).toBe(404);
      expect(errors).toEqual([]);
    } finally {
      await context.close();
    }
  });
}
