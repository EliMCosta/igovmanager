const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'en-US' });
  await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
  const page = await context.newPage();
  try {
    const response = await page.goto(new URL(data.process, data.base).href);
    expect(response.status()).toBe(200);
    await expect(page.getByRole('heading', { name: 'Continuous monitoring', exact: true })).toBeVisible();
    await expect(page.getByText('Outdated measurement', { exact: true })).toBeVisible();
    await expect(page.getByText('Improving', { exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: data.stream, exact: true })).toBeVisible();
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
      expect(report.violations.map(v => ({ id: v.id, targets: v.nodes.map(n => n.target) }))).toEqual([]);
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.screenshot({ path: `${data.artifacts}/monitoring-${width}.png`, fullPage: true });
    }
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.keyboard.press('Tab');
    expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    await page.getByRole('link', { name: 'Improve from this measurement', exact: true }).click();
    await expect(page.locator('[name=indicator]')).toBeDisabled();
    await page.locator('[name=priority]').selectOption('HIGH');
    await page.locator('.form-actions-sticky button[type=submit]').click();
    await expect(page.locator('[name=priority]')).toHaveValue('HIGH');
    await expect(page.getByText('Explain the urgency and strategic contribution of this priority.', { exact: true }).first()).toBeVisible();
    await page.locator('[name=priority_reason]').fill('Restore the public service commitment');
    await page.locator('[name=value_stream]').selectOption({ label: data.stream });
    await page.locator('.form-actions-sticky button[type=submit]').click();
    await expect(page.getByRole('heading', { name: 'Originating measurement', exact: true })).toBeVisible();
    await page.getByRole('link', { name: 'Training and communication', exact: true }).click();
    await expect(page.locator('[name=readiness_area]')).toHaveValue('TRAINING');
    await page.locator('[name=mode]').selectOption('create');
    await page.locator('.form-actions-sticky button[type=submit]').click();
    await expect(page.getByRole('heading', { name: 'Operational readiness', exact: true })).toBeVisible();
    await page.screenshot({ path: `${data.artifacts}/origin-and-readiness.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 1000 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    const cycleReport = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
    expect(cycleReport.violations.map(v => v.id)).toEqual([]);
    console.log('Continuous monitoring, measurement origin, priority validation and readiness workflow passed.');
  } finally { await context.close(); await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
