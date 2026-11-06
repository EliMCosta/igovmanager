const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const { reveal } = require('./helpers');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}, locale: 'en-US'});
    await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('dialog', dialog => dialog.accept());
    await page.goto(new URL(data.path, data.base).href);
    const form = page.locator('form[data-contract-review]');
    const start = form.locator('[name="period_start"]');
    const end = form.locator('[name="period_end"]');
    const setPeriod = async period => {
      await (await reveal(start)).fill(period.period_start);
      await end.fill(period.period_end);
      await end.dispatchEvent('change');
    };
    const measurements = form.locator('[name="measurements"]');
    const save = form.locator('.form-actions-sticky button[type="submit"]');
    await expect(start).toHaveValue(data.current.period_start);
    await expect(end).toHaveValue(data.current.period_end);
    await expect(measurements.locator('option')).toHaveCount(1);
    await (await reveal(measurements)).selectOption(data.current.id);
    await form.locator('[name="summary"]').fill('Monthly service review');
    const gross = form.locator('[name="gross_amount"]');
    await (await reveal(gross)).fill(data.language === 'en' ? '1,000.00' : '1.000,00');
    const preview = new Intl.NumberFormat(data.language, {minimumFractionDigits: 2}).format(1000);
    await expect(form.locator('[data-monitoring-summary]')).toContainText(preview);
    await form.locator('[name="recommendation"]').selectOption('ACCEPT');
    await setPeriod(data.previous);
    await expect(measurements.locator('option')).toHaveAttribute('value', data.previous.id);
    await expect(measurements).toHaveValues([]);
    await expect(form.locator('[name="summary"]')).toHaveValue('Monthly service review');
    // A failed refresh prevents saving stale choices; retry recovers without losing text.
    await page.route('**/*measurement_options=1*', route => route.fulfill({status: 503, body: 'Unavailable'}));
    await setPeriod(data.current);
    await expect(form.locator('[data-measurement-error]')).toBeVisible();
    await expect(save).toBeDisabled();
    await page.unroute('**/*measurement_options=1*');
    await form.locator('[value="load_measurements"]').click();
    await expect(measurements.locator('option')).toHaveAttribute('value', data.current.id);
    await expect(save).toBeEnabled();
    await setPeriod(data.previous);
    await expect(measurements.locator('option')).toHaveAttribute('value', data.previous.id);
    await (await reveal(measurements)).selectOption(data.previous.id);
    for (const width of [1440, 390]) {
      await page.setViewportSize({width, height: 1000});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      const report = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
      expect(report.violations.map(v => ({id:v.id, nodes:v.nodes.map(n=>n.target)}))).toEqual([]);
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({path: `${data.artifacts}/monthly-review-${data.language}-${width}.png`, fullPage:true});
    }
    // The explicit reload also works with JavaScript disabled and keeps draft fields.
    const nojs = await browser.newContext({javaScriptEnabled:false});
    await nojs.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
    const plain = await nojs.newPage();
    await plain.bringToFront();
    await plain.goto(new URL(data.path,data.base).href);
    await plain.locator('[name="summary"]').fill('Preserved draft');
    await plain.locator('[name="period_start"]').fill(data.previous.period_start);
    await plain.locator('[name="period_end"]').fill(data.previous.period_end);
    await plain.locator('[value="load_measurements"]').focus();
    await plain.keyboard.press('Enter');
    await expect(plain.locator('[name="summary"]')).toHaveValue('Preserved draft');
    await expect(plain.locator('[name="measurements"] option')).toHaveAttribute('value', data.previous.id);
    await nojs.close();
    await page.bringToFront();
    await save.click();
    await expect(page).not.toHaveURL(new RegExp('/reviews/new/'));
    await expect(page.locator('form[data-contract-review]')).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
