const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { PASSWORD } = require('./helpers');

for (const [language, createLabel, childLabel] of [
  ['en', 'New process', 'Add child'],
  ['pt-br', 'Novo processo', 'Adicionar item filho'],
  ['es', 'Nuevo proceso', 'Añadir elemento secundario'],
]) {
  test(`process hierarchy and hub in ${language}`, async ({ browser, baseURL }, testInfo) => {
    const context = await browser.newContext({ baseURL, locale: language });
    const page = await context.newPage();
    let originalLanguage;
    try {
      await page.goto('/account/login/');
      await page.locator('details').filter({ has: page.locator('#language-select') }).locator('summary').click();
      await page.locator('#language-select').selectOption(language);
      await page.locator('.language-selector button[type=submit]').click();
      await page.locator('[name=username]').fill('bruno.governanca');
      await page.locator('[name=password]').fill(PASSWORD);
      await page.locator('.login-card button[type=submit]').click();
      await expect(page).toHaveURL(/\/management\/$/);
      originalLanguage = await page.locator('html').getAttribute('lang');
      // The authenticated preference can override the anonymous language cookie.
      const languageMenu = page.locator('details').filter({ has: page.locator('#language-select') });
      await languageMenu.locator('summary').click();
      await page.locator('#language-select').selectOption(language);
      await page.locator('.language-selector button[type=submit]').click();
      await expect(page.locator('html')).toHaveAttribute('lang', language);
      const catalogLink = page.locator('a[href="/management/processes/"]').first();
      if (!(await catalogLink.isVisible())) {
        await page.locator('details').filter({ has: catalogLink }).locator('summary').first().click();
      }
      await catalogLink.click();
      await page.getByRole('link', { name: createLabel, exact: true }).click();
      const suffix = `${Date.now()}-${language}`;
      const fill = async (code, name) => {
        await page.locator('[name=code]').fill(code);
        await page.locator('[name=name]').fill(name);
        await page.locator('[name=description]').fill('Catalog browser acceptance');
        await page.locator('[name=purpose]').fill('Make process ownership and delivery clear');
        await page.locator('[name=inputs]').fill('Request');
        await page.locator('[name=outputs]').fill('Verified result');
        await page.locator('[name=category]').selectOption({ index: 1 });
        const owner = await page.locator('[name=owner] option').evaluateAll(options => options.find(o => o.textContent.includes('Bruno')).value);
        await page.locator('[name=owner]').selectOption(owner);
        await page.locator('[name=next_review]').fill('2027-12-01');
      };
      await fill(`GR-${suffix}`, `Process group ${suffix}`);
      await page.locator('[name=classification_level]').selectOption('PROCESS_GROUP');
      await page.locator('#id_unit').selectOption({ index: 1 });
      await page.locator('.form-actions-sticky button[type=submit]').click();
      await expect(page.locator('h1')).toHaveText(`Process group ${suffix}`);
      const groupUrl = page.url();
      await page.getByRole('link', { name: childLabel, exact: true }).click();
      await expect(page.locator('[name=classification_level]')).toHaveValue('PROCESS');
      await expect(page.locator('[name=parent]')).toBeDisabled();
      await fill(`PR-${suffix}`, `Child process ${suffix}`);
      await page.locator('.form-actions-sticky button[type=submit]').click();
      await expect(page.locator('h1')).toHaveText(`Child process ${suffix}`);
      await expect(page.locator('nav a').filter({ hasText: `Process group ${suffix}` })).toHaveAttribute('href', new URL(groupUrl).pathname);
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
        expect(report.violations.map(v => ({ id: v.id, targets: v.nodes.map(n => n.target) }))).toEqual([]);
        await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
        await page.screenshot({ path: testInfo.outputPath(`process-${language}-${width}.png`), fullPage: true });
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.keyboard.press('Tab');
      expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
      await page.locator('#improvement a[href$="/start/"]').click();
      await expect(page.locator('[name=title]')).toHaveValue(`Child process ${suffix}`);
      await page.locator('.form-actions-sticky button[type=submit]').click();
      await expect(page.locator('nav[aria-label]').filter({ has: page.locator('[aria-current="step"]') })).toBeVisible();
    } finally {
      if (originalLanguage && await page.locator('#language-select').count()) {
        await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
        const preferences = page.locator('details').filter({ has: page.locator('#language-select') });
        if ((await preferences.getAttribute('open')) === null) await preferences.locator('summary').click();
        await page.locator('#language-select').selectOption(originalLanguage);
        await page.locator('.language-selector button[type=submit]').click();
      }
      await context.close();
    }
  });
}
