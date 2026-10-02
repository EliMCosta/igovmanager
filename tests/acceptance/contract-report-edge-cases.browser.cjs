const { chromium, expect } = require('@playwright/test');
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(data.url);
    const unit = page.locator('[data-filter="unit"]');
    const total = page.locator('#finance [data-total="value"]');
    const count = page.locator('#finance [data-count]');
    const overview = await page.locator('#overview').innerText();
    // Babel and browser CLDR versions may differ in spacing around a currency code.
    const checkMoney = async (amount) => expect.poll(async () =>
      (await total.innerText()).replace(/\s/g, '')
    ).toBe(amount.replace(/\s/g, ''));
    await checkMoney(data.amounts.all);
    await unit.selectOption('R0');
    await checkMoney(data.amounts.large);
    await page.locator('[data-clear]').click();
    await page.locator('[data-facet="unit"] .legend tbody tr').last().click();
    await expect(count).toHaveText('2');
    await checkMoney(data.amounts.other);
    await unit.selectOption(data.other_unit_code);
    await expect(count).toHaveText('1');
    await checkMoney(data.amounts.other_unit);
    await unit.selectOption(data.constructor_unit_code);
    await expect(count).toHaveText('1');
    await checkMoney(data.amounts.constructor);
    await page.locator('[data-clear]').click();
    await page.locator('[data-filter="q"]').fill('Rounding');
    await checkMoney(data.amounts.rounding);
    const rowShare = await page.locator('#finance tbody tr:not([hidden]) td').nth(8).innerText();
    await expect(page.locator('#finance [data-paid-share]')).toHaveText(rowShare);
    expect(rowShare).toMatch(/1[.,]3%/);
    expect(await page.locator('#overview').innerText()).toBe(overview);
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
