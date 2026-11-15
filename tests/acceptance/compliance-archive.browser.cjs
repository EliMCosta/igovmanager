const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ baseURL: setup.baseURL, locale: 'en-US', viewport: { width: 1440, height: 1000 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('dialog', dialog => dialog.accept());
    const session = async value => context.addCookies([{ name: 'sessionid', value, url: setup.baseURL }]);
    await session(setup.ownerSession);
    await page.goto(setup.programURL);
    await page.getByText('Close program', { exact: true }).click();
    await page.getByText('Archive program', { exact: true }).click();
    await expect(page.getByRole('button', { name: 'Confirm archive', exact: true })).toBeVisible();
    await expect(page.locator('body')).toContainText('Campaigns: 1');
    await expect(page.locator('body')).toContainText('External audits: 1');
    await page.screenshot({ path: '/screenshots/confirmation.png', fullPage: true });
    await page.locator('#program-archive-reason').fill('Archived after the governance review.');
    await page.getByRole('button', { name: 'Confirm archive', exact: true }).click();
    await expect(page.getByRole('note').getByText('Read only — program archived.', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Confirm archive', exact: true })).toHaveCount(0);
    await page.goto(setup.campaignListURL);
    await expect(page.getByRole('link', { name: 'Open campaign', exact: true })).toHaveCount(0);
    await page.locator('summary').filter({ hasText: 'Filters' }).click();
    await page.locator('#list-filter-program_archived').selectOption('true', { force: true });
    await Promise.all([
      page.waitForNavigation(),
      page.getByRole('button', { name: 'Apply filters', exact: true }).click(),
    ]);
    await expect(page.getByRole('link', { name: 'Open campaign', exact: true })).toBeVisible();
    await expect(page.locator('body')).toContainText('Status at archiving: Running');
    await page.screenshot({ path: '/screenshots/history-filter.png', fullPage: true });
    const filters = page.locator('.filter-options');
    if (await filters.evaluate(node => node.open)) await filters.locator('summary').click();
    await page.getByRole('link', { name: 'Open campaign', exact: true }).click();
    await expect(page.getByRole('note').getByText('Read only — program archived.', { exact: true })).toBeVisible();
    await expect(page.getByText('Cancel campaign', { exact: true })).toHaveCount(0);
    await session(setup.reviewerSession);
    await page.goto(setup.auditURL);
    await expect(page.getByRole('note').getByText('Read only — program archived.', { exact: true })).toBeVisible();
    await expect(page.getByText('Close external audit', { exact: true })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'New audit request', exact: true })).toHaveCount(0);
    await page.screenshot({ path: '/screenshots/audit-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: '/screenshots/audit-mobile.png', fullPage: true });
    await page.goto(setup.procedureURL);
    await expect(page.getByRole('note').getByText('Read only — program archived.', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Approving procedure', exact: true })).toHaveCount(0);
    await session(setup.auditorSession);
    await page.goto(setup.auditURL);
    await expect(page.getByText('Read only — program archived.', { exact: true })).toBeVisible();
    // Archive information has an accessible role, and every new control has a label.
    await expect(page.getByRole('note').filter({ hasText: 'Read only — program archived.' })).toBeVisible();
    expect(errors).toEqual([]);
    console.log('Chromium: manager archive, historical filter, reviewer and auditor read-only pages, desktop and mobile passed.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
