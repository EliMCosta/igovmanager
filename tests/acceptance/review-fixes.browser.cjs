const { chromium, expect } = require('@playwright/test');
const fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: 'en-US', viewport: { width: 1440, height: 1000 } });
    await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const go = async path => {
      const response = await page.goto(new URL(path, data.base).href);
      expect(response.status()).toBe(200);
      await expect(page.locator('main')).toBeVisible();
    };
    if (data.step === 'overview') {
      await go(data.listing);
      await expect(page.locator(`main a[href^="${data.record}"]`).first()).toBeVisible();
    } else if (data.step === 'renewal') {
      await go(data.record);
      await expect(page.locator(`main a[href^="${data.start}"]`)).toHaveCount(0);
      await go(data.start);
      const form = page.locator('form').filter({ has: page.locator('[name="target_date"]') });
      await form.locator('[name="target_date"]').fill(data.target);
      await form.locator('button:not([type]), button[type="submit"]').click();
      await expect(page.locator('.error-summary')).toContainText('already completed for this contract term');
    } else if (data.step === 'query') {
      const path = new URL(data.tasks, data.base);
      path.searchParams.set('tab', 'managed');
      path.searchParams.set('query', 'cf.asset_code = "00123"');
      await go(path.href);
      await expect(page.locator(`main a[href^="${data.wanted}"]`).first()).toBeVisible();
      const response = await page.request.get(new URL('/api/v1/tasks/', data.base).href, { params: { query: 'cf.asset_code = "00123"' } });
      expect(response.status()).toBe(200);
      expect((await response.json()).results.map(row => row.title)).toEqual(['Inventory 00123']);
    } else {
      throw new Error(`Unknown step: ${data.step}`);
    }
    expect(errors).toEqual([]);
    await page.screenshot({ path: `${data.artifacts}/${data.step}.png`, fullPage: true });
    await context.close();
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
