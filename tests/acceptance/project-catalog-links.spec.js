const fs = require('node:fs');
const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { hrefTo, submitAndWait } = require('./helpers');

for (const width of [1440, 768, 390]) {
  for (const theme of ['light', 'dark']) {
    test(`project catalog links — ${width}px ${theme}`, async ({ browser }, testInfo) => {
      test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, 'Requires isolated project-catalog-links.seed.py');
      const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, 'utf8'));
      const baseURL = process.env.ACCEPTANCE_BASE_URL;
      const context = await browser.newContext({ locale: "en-US", baseURL, viewport: { width, height: 1000 }, reducedMotion: 'reduce' });
      await context.addCookies([{ name: 'sessionid', value: fixture.session, url: baseURL }]);
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      try {
        const base = `/manage/portfolio/projects/${fixture.project}`;
        await page.goto(`${base}/edit/`);
        await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
        await expect(page.locator('select[name="products"], select[name="services"]')).toHaveCount(0);
        const editor = page.locator('[data-project-catalog-links]');
        const item = editor.locator(`[data-catalog-item="${fixture.product}"]`);
        await item.locator('details').evaluate(element => { element.open = true; });
        await expect(page.locator('[data-project-tabs] a').filter({ hasText: /^Versions and releases$/ })).toHaveCount(0);
        const itemCheckbox = item.locator('input[data-item-only]');
        const version = page.locator(`input[data-version-toggle][value="${fixture.version}"]`);
        await itemCheckbox.uncheck();
        await expect(version).not.toBeChecked();
        await version.focus();
        await page.keyboard.press('Space');
        await expect(itemCheckbox).toBeChecked();
        const row = version.locator('xpath=..').locator('..');
        await expect(row.locator('[data-version-releases]')).toBeVisible();
        await expect(row.locator(`input[value="${fixture.releases[2]}"]`)).toHaveCount(0);
        const release = row.locator(`input[value="${fixture.releases[0]}"]`);
        await release.check();
        await page.getByRole('button', { name: 'Save settings', exact: true }).focus();
        await Promise.all([
          page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
          page.keyboard.press('Enter'),
        ]);
        await expect(page.getByRole('alert').filter({ hasText: 'Project updated.' })).toBeVisible();
        await expect(version).toBeChecked();
        await expect(release).toBeChecked();
        await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
        await page.screenshot({ path: testInfo.outputPath('catalog-settings.png'), fullPage: true });
        const accessibility = await new AxeBuilder({ page }).include('.form-panel').include('[data-project-tabs]').analyze();
        expect(accessibility.violations).toEqual([]);
        if (width === 768) {
          await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBeTruthy();
        await page.goto(`${base}/`);
        await expect(page.locator(`a${hrefTo(`/manage/management/releases/${fixture.releases[0]}/`)}`)).toBeVisible();
        await expect(page.locator(`a${hrefTo(`/manage/management/releases/${fixture.releases[1]}/`)}`)).toHaveCount(0);
        await page.screenshot({ path: testInfo.outputPath('catalog-overview.png'), fullPage: true });
        await page.goto(`${base}/edit/`);
        await version.uncheck();
        await expect(release).not.toBeChecked();
        // An active project must keep a product or service contribution.
        await version.check();
        await submitAndWait(page, page.getByRole('button', { name: 'Save settings', exact: true }));
        await expect(page.getByRole('alert').filter({ hasText: 'Project updated.' })).toBeVisible();
        expect(errors).toEqual([]);
      } finally {
        await context.close();
      }
    });
  }
}
