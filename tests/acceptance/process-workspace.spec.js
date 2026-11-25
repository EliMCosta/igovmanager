const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { PASSWORD, endsWith, expectPage, hrefTo, setLanguage, reveal, submitAndWait } = require('./helpers');

for (const [language, createLabel, childLabel] of [
  ['en', 'New process', 'Add child'],
  ['pt-br', 'Novo processo', 'Adicionar item filho'],
  ['es', 'Nuevo proceso', 'Añadir elemento secundario'],
]) {
  test(`process hierarchy and hub in ${language}`, async ({ browser, baseURL }, testInfo) => {
    const context = await browser.newContext({ baseURL, locale: 'en-US' });
    const page = await context.newPage();
    let originalLanguage;
    let originalLocale;
    try {
      await page.goto('/account/login/');
      await page.locator('[name=username]').fill('bruno.governanca');
      await page.locator('[name=password]').fill(PASSWORD);
      await page.locator('.login-card button[type=submit]').click();
      await expectPage(page, '/manage/tasks/');
      originalLanguage = await page.locator('#language-select').inputValue();
      originalLocale = await page.locator('html').getAttribute('lang');
      // Capture the original selection before changing the authenticated preference.
      await setLanguage(page, language);
      await expect(page.locator('html')).toHaveAttribute('lang', language);
      const catalogLink = page.locator(`a${hrefTo('/manage/portfolio/processes/')}`).first();
      if (!(await catalogLink.isVisible())) {
        await page.locator('details').filter({ has: catalogLink }).locator('summary').first().click();
      }
      await catalogLink.click();
      await page.getByRole('link', { name: createLabel, exact: true }).click();
      const suffix = `${Date.now()}-${language}`;
      const field = name => reveal(page.locator(`#id_${name}`));
      const fill = async (code, name) => {
        await (await field('code')).fill(code);
        await (await field('name')).fill(name);
        await (await field('description')).fill('Catalog browser acceptance');
        await (await field('purpose')).fill('Make process ownership and delivery clear');
        await (await field('inputs')).fill('Request');
        await (await field('outputs')).fill('Verified result');
        await (await field('category')).selectOption({ index: 1 });
        const owner = await page.locator('#id_owner option').evaluateAll(options => options.find(o => o.textContent.includes('Bruno')).value);
        await (await field('owner')).selectOption(owner);
        await (await field('next_review')).fill('2027-12-01');
      };
      await fill(`GR-${suffix}`, `Process group ${suffix}`);
      await (await field('classification_level')).selectOption('PROCESS_GROUP');
      await (await field('unit')).selectOption({ index: 1 });
      await submitAndWait(page, page.locator('.form-actions-sticky button[type=submit]'));
      await expect(page.locator('h1')).toHaveText(`Process group ${suffix}`);
      const groupUrl = page.url();
      await page.getByRole('link', { name: childLabel, exact: true }).click();
      await expect(page.locator('[name=classification_level]')).toHaveValue('PROCESS');
      await expect(page.locator('[name=parent]')).toBeDisabled();
      await fill(`PR-${suffix}`, `Child process ${suffix}`);
      // A new process opens the steps editor by default; this journey stays on the process hub.
      const defineSteps = await reveal(page.locator('#id_define_steps'));
      await expect(defineSteps).toBeChecked();
      await defineSteps.uncheck();
      await submitAndWait(page, page.locator('.form-actions-sticky button[type=submit]'));
      await expect(page.locator('h1')).toHaveText(`Child process ${suffix}`);
      await expect(page.locator('.detail-header-meta .ui-badge')).toHaveCount(2);
      await expect(page.locator('#relationships h2')).toHaveCount(1);
      await expect(page.locator('#relationships h3')).toHaveCount(4);
      await expect(page.locator(`nav a${hrefTo(new URL(groupUrl).pathname)}`).filter({ hasText: `Process group ${suffix}` })).toHaveCount(1);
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
      await page.locator(`#improvement a${endsWith("href", "/start/")}`).click();
      await expect(page.locator('[name=title]')).toHaveValue(`Child process ${suffix}`);
      await submitAndWait(page, page.locator('.form-actions-sticky button[type=submit]'));
      await page.locator('details.workflow-roadmap > summary').click();
      await expect(page.locator('ol.workflow-stepper[aria-label] [aria-current="step"]')).toBeVisible();
    } finally {
      if (originalLanguage !== undefined && await page.locator('#language-select').count()) {
        await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
        await setLanguage(page, originalLanguage, originalLocale);
      }
      await context.close();
    }
  });
}
