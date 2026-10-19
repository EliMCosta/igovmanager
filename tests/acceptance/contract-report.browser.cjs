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
    await expect(page.locator('html')).toHaveAttribute('lang', data.language);
    const overview = await page.locator('#overview').innerText();
    const money = new Intl.NumberFormat(data.language, {style: 'currency', currency: 'BRL', useGrouping: 'always'});
    const share = new Intl.NumberFormat(data.language, {minimumFractionDigits: 1, maximumFractionDigits: 1, useGrouping: 'always'});
    const unit = page.locator('[data-filter="unit"]');
    const search = page.locator('[data-filter="q"]');
    const clear = page.locator('[data-clear]');
    const all = {value: 1500, adjustments: 50, committed: 600, settled: 5400, paid: 5200};
    const zeros = {value: 0, adjustments: 0, committed: 0, settled: 0, paid: 0};

    async function check(count, totals, percentage) {
      await expect(page.locator('#finance [data-count]')).toHaveText(String(count));
      await expect(page.locator('#finance tbody tr[data-id]:not([hidden])')).toHaveCount(count);
      for (const [key, value] of Object.entries(totals)) {
        await expect(page.locator(`#finance [data-total="${key}"]`)).toHaveText(money.format(value));
      }
      await expect(page.locator('#finance [data-paid-share]')).toHaveText(
        percentage === null ? '—' : `${share.format(percentage)}%`
      );
      expect(await page.locator('#overview').innerText()).toBe(overview);
    }

    await check(3, all, 200 * 100 / 1550);
    await unit.selectOption('ADM');
    await check(1, {...zeros, value: 500}, 0);
    await unit.selectOption('TIC');
    await check(2, {...all, value: 1000}, 200 * 100 / 1050);
    await search.fill('UNDATED');
    await check(1, {...zeros, settled: 5000, paid: 5000}, null);
    await search.fill('no matching contract');
    await check(0, zeros, null);
    await clear.click();
    await check(3, all, 200 * 100 / 1550);

    // Chart selection must use the same totals path as the dropdown.
    await page.locator('[data-facet="unit"] .legend [data-key="ADM"]').click();
    await check(1, {...zeros, value: 500}, 0);
    await clear.click();
    await check(3, all, 200 * 100 / 1550);

    // On a phone the page keeps its width: cards stack and wide tables scroll inside a focusable region.
    await page.setViewportSize({width: 390, height: 844});
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
    for (const card of await page.locator('.card').all()) {
      expect(await card.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    }
    const register = page.locator('.table-scroll[aria-labelledby="register-title"]');
    await expect(register).toHaveAttribute('tabindex', '0');
    await register.focus();
    await page.keyboard.press('ArrowRight');
    await expect.poll(() => register.evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
