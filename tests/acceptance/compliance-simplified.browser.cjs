const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: "en-US", baseURL: setup.baseURL, viewport: { width: 1440, height: 1080 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    async function useSession(value) {
      await context.addCookies([{ name: 'sessionid', value, url: setup.baseURL }]);
    }
    await useSession(setup.ownerSession);
    await page.goto(setup.executeURL);
    await page.locator('[name="result"]').selectOption(setup.partial);
    await page.locator('[name="actual_maturity"][value="2"]').check();
    await page.locator('[name="justification"]').fill('Improper permissions in the sample.');
    await page.locator('[name="tests-0-result"]').selectOption('FAIL');
    await page.locator('[name="tests-0-notes"]').fill('Two accounts need review.');
    await page.locator('[name="risks"]').selectOption(setup.risk);
    await page.getByText('Add evidence', { exact: true }).click();
    await page.locator('[name="evidence-title"]').fill('Initial sample');
    await page.locator('[name="evidence-file"]').setInputFiles({ name: 'sample.txt', mimeType: 'text/plain', buffer: Buffer.from('Initial sample') });
    await page.screenshot({ path: '/screenshots/assessment-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
    await page.screenshot({ path: '/screenshots/assessment-mobile.png', fullPage: true });
    await page.getByRole('button', { name: 'Save and submit', exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === setup.detailURL);
    await expect(page.getByRole('link', { name: 'Perform assessment', exact: true })).toHaveCount(0);
    await page.setViewportSize({ width: 1440, height: 1080 });
    await useSession(setup.reviewerSession);
    await page.reload();
    await page.getByText('Forward correction in this review', { exact: true }).click();
    await page.locator('[name="severity"]').selectOption('HIGH');
    await page.locator('[name="remediation_due_date"]').fill(setup.dueDate);
    await page.locator('[name="create_action"]').check();
    await page.locator('[name="action_title"]').fill('Review access');
    await page.locator('[name="action_description"]').fill('Remove improper permissions.');
    await page.locator('[name="action_due_date"]').fill(setup.dueDate);
    await page.getByRole('button', { name: 'Validate assessment', exact: true }).click();
    await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
    const findingURL = page.url();
    await useSession(setup.ownerSession);
    await page.reload();
    const completion = page.locator('form[action*="/move/COMPLETED/"]');
    await completion.locator('[name="title"]').fill('Proof of correction');
    await completion.locator('[name="file"]').setInputFiles({ name: 'correction.txt', mimeType: 'text/plain', buffer: Buffer.from('Permissions corrected') });
    await completion.locator('[name="completion_notes"]').fill('Accounts reviewed and corrected.');
    await completion.getByRole('button', { name: 'Conclude action', exact: true }).click();
    await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);
    await expect(page.getByText('Accounts reviewed and corrected.', { exact: false })).toBeVisible();
    await page.screenshot({ path: '/screenshots/correction.png', fullPage: true });
    await page.getByRole('link', { name: 'Reevaluate this control', exact: true }).click();
    await expect(page.locator('[data-control-picker]')).toContainText(setup.controlCode);
    await page.locator('[name="due_date"]').fill(setup.dueDate);
    await page.getByRole('button', { name: 'Create campaign', exact: true }).click();
    await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
    await page.getByText('Campaign administration', {exact: true}).click();
    await page.getByRole('link', { name: 'Export results', exact: true }).click();
    await expect(page.locator('[name="campaign"] option:checked')).toContainText('Reassessment');
    await page.locator('[name="format"]').selectOption('BOTH');
    await page.getByRole('button', { name: 'Generate report', exact: true }).click();
    await expect(page.locator('#report-results tbody tr')).toHaveCount(2);
    const poll = await page.waitForResponse(response => response.url().includes('/compliance/reports/') && response.request().headers()['hx-request'] === 'true');
    expect(poll.status()).toBe(200);
    await page.screenshot({ path: '/screenshots/exports.png', fullPage: true });
    await useSession(setup.auditorSession);
    await page.goto(findingURL);
    await expect(page.getByRole('link', { name: 'Reevaluate this control', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Conclude action', exact: true })).toHaveCount(0);
    expect(errors).toEqual([]);
    console.log('Chromium: assessment, review, correction, reassessment, export and auditor view verified; desktop and mobile.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
