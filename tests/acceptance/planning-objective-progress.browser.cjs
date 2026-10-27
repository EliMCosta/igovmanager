const {chromium, expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
    await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(new URL(data.url, data.base).href);
    const preview = page.locator('[data-objective-progress]');
    await expect(preview.locator('[data-progress-choose]')).toBeVisible();
    await page.locator('#id_objective_version').selectOption(data.objective);
    await expect(preview.locator('[data-progress-value]')).toHaveText('50');
    await expect(preview).toContainText('Progresso calculado:');
    await expect(preview.locator('[data-progress-available]')).toBeVisible();
    await page.locator('#id_progress_percent').fill('55');
    await expect(preview.locator('[data-progress-delta]')).toHaveText('5');
    await expect(preview.locator('[data-progress-reason]')).toBeHidden();
    await page.locator('#id_progress_percent').fill('70');
    await expect(preview.locator('[data-progress-delta]')).toHaveText('20');
    await expect(preview.locator('[data-progress-reason]')).toBeVisible();
    await page.locator('#id_objective_version').selectOption(data.other);
    await expect(preview.locator('[data-progress-unavailable]')).toBeVisible();
    await expect(preview.locator('[data-progress-available]')).toBeHidden();
    await expect(page.locator('#id_progress_percent')).toHaveValue('70');
    // Changing the objective never overwrites the percentage or narrative already entered.
    await page.locator('#id_objective_version').selectOption(data.objective);
    await page.locator('#id_status').selectOption('ACTIVE');
    await page.locator('#id_narrative').fill('Delivery report.');
    await page.getByRole('button', {name: 'Salvar', exact: true}).click();
    await expect(page.locator('#id_deviation_reason_error')).toBeVisible();
    await expect(preview.locator('[data-progress-delta]')).toHaveText('20');
    await page.locator('#id_deviation_reason').fill('Delivery preceded the measurement.');
    for (const width of [1440, 390]) {
      await page.setViewportSize({width, height: 1000});
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.screenshot({path: `${data.artifacts}/progress-${width}.png`, fullPage: true});
    }
    const report = await new AxeBuilder({page}).include('.form-panel').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
    expect(report.violations.map(v => ({id: v.id, targets: v.nodes.map(n => n.target)}))).toEqual([]);
    await page.locator('#id_progress_percent').focus();
    await page.locator('#id_progress_percent').press('Tab');
    await expect(page.locator('#id_deviation_reason')).toBeFocused();
    await page.getByRole('button', {name: 'Salvar', exact: true}).click();
    await page.waitForURL(url => !url.pathname.includes('/create/'));
    expect(errors).toEqual([]);
    console.log('Objective comparison, validation, saved report, mobile layout and Axe: passed.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exit(1);});
