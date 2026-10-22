const { chromium, expect } = require('@playwright/test');
const fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const editor = await browser.newContext({ locale: 'en-US' });
    await editor.addCookies([{ name: 'sessionid', value: data.editorSession, url: data.base }]);
    const editPage = await editor.newPage();
    await editPage.goto(new URL(data.detail, data.base).href);
    await editPage.getByRole('textbox', { name: /^Title/ }).fill(data.privateTitle);
    await editPage.getByRole('button', { name: 'Save title', exact: true }).click();
    await expect(editPage.getByRole('heading', { name: data.privateTitle, level: 1, exact: true })).toBeVisible();
    await editor.close();

    const reader = await browser.newContext({ locale: 'en-US', reducedMotion: 'reduce' });
    await reader.addCookies([{ name: 'sessionid', value: data.readerSession, url: data.base }]);
    const page = await reader.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(new URL(data.list, data.base).href);
      const approved = page.getByRole('link', { name: data.approvedTitle, exact: true });
      await expect(approved).toBeVisible();
      await expect(page.locator('main')).not.toContainText(data.privateTitle);
      await page.screenshot({ path: `${data.artifacts}/publication-list-${width}.png`, fullPage: true });
      await approved.click();
      await expect(page.getByRole('heading', { name: data.approvedTitle, level: 1, exact: true })).toBeVisible();
      await expect(page.locator('main')).not.toContainText(data.privateTitle);
      await expect(page.getByRole('button', { name: 'Save title' })).toHaveCount(0);
      await expect(page.getByRole('link', { name: 'View on portal' })).toBeVisible();
      await page.screenshot({ path: `${data.artifacts}/publication-detail-${width}.png`, fullPage: true });
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width + 1);
      await page.goto(new URL(data.list, data.base).href);
      const search = page.locator('input[name="q"]');
      await search.fill('Private editorial');
      await search.press('Enter');
      await page.waitForURL(url => url.searchParams.get('q') === 'Private editorial');
      await expect(approved).toHaveCount(0);
      await search.fill('Approved organizational');
      await search.press('Enter');
      await page.waitForURL(url => url.searchParams.get('q') === 'Approved organizational');
      await expect(approved).toBeVisible();
    }
    expect(errors).toEqual([]);
    await reader.close();
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
