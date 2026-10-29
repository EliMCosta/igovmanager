const { chromium, expect } = require('@playwright/test');
const fs = require('fs');
const { submitAndWait } = require('./helpers');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'en-US' });
  await context.tracing.start({ screenshots: true, snapshots: true });
  const page = await context.newPage();
  page.on('dialog', dialog => dialog.accept());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  async function identity(name) {
    await context.clearCookies();
    await context.addCookies([{ name: 'sessionid', value: data[name + 'Session'], url: data.base }]);
  }
  async function go(path) {
    const response = await page.goto(new URL(path, data.base).href);
    expect(response.status()).toBe(200);
  }
  async function fields(values, form = page.locator('.form-panel form')) {
    for (const [name, value] of Object.entries(values)) {
      const field = form.locator(`[name="${name}"]`);
      const tag = await field.evaluate(el => el.tagName);
      if (tag === 'SELECT') await field.selectOption(String(value));
      else await field.fill(String(value));
    }
  }
  async function save(values) {
    await fields(values);
    await Promise.all([page.waitForNavigation(), page.locator('.form-actions-sticky button[type="submit"]').click()]);
    await expect(page.locator('.error-summary')).toHaveCount(0);
  }
  try {
    await identity('manager');
    await go(data.workspace);
    await page.getByRole('link', { name: 'Create compliance baseline', exact: true }).click();
    await save({ program: data.program, release: data.release, action: data.action,
      scope: 'Digital services', expected_result: 'Effective controls',
      verification_method: 'Internal assessment with evidence', resources: 'Action team and budget' });
    await expect(page.getByRole('heading', { name: 'Copy SCF catalog controls' })).toBeVisible();
    await page.locator('[name="q"]').fill(data.controlCode);
    await page.locator('[name="q"]').press('Enter');
    await page.waitForURL(url => url.searchParams.get('q') === data.controlCode);
    await page.locator(`[name="controls"][value="${data.control}"]`).check();
    await page.locator('[name="rationale"]').fill('Control selected for the cycle');
    await submitAndWait(page, page.getByRole('button', { name: 'Copy selected controls', exact: true }));
    await page.getByRole('link', { name: 'Configure controls, guardians and evaluations' }).click();
    const baselineUrl = page.url();
    await page.locator('#baseline-defaults > summary').click();
    const defaults = page.locator('form').filter({ has: page.getByRole('button', { name: 'Apply to all', exact: true }) });
    await fields({ owner: data.manager, target_maturity: '3', execution_mode: 'LOCAL', cadence: 'ANNUAL' }, defaults);
    await submitAndWait(page, defaults.getByRole('button', { name: 'Apply to all', exact: true }));
    await submitAndWait(page, page.getByRole('button', { name: 'Confirm and apply', exact: true }));
    await expect(page.getByRole('button', { name: 'Enable revision', exact: true })).toBeDisabled();
    await go(data.approval);
    await page.locator('#recorder-plan').selectOption(data.approver);
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Submit for approval', exact: true }).click()]);
    await identity('approver');
    await go(data.approval);
    for (const reference of ['ATA-PDCA-APPRAISAL', 'ATA-PDCA-APPROVAL']) {
      await go(data.approval);
    await page.getByRole('link', { name: 'Register deliberation', exact: true }).click();
    await save({ outcome: 'APPROVED', reference, decided_on: data.today,
      opinion: 'Control planning approved', evidence_url: 'https://atas.example.invalid/pdca-browser' });
    }
    await identity('manager');
    await go(baselineUrl);
    await submitAndWait(page, page.getByRole('button', { name: 'Enable revision', exact: true }));
    await expect(page.getByRole('button', { name: 'Enable revision', exact: true })).toHaveCount(0);
    await go(data.workspace);
    await page.getByRole('link', { name: 'Analyze results and decide', exact: true }).click();
    await fields({ action: data.action, analysis: 'The configuration needs adjustment', disposition: 'CORRECT', rationale: 'Correct and verify effectiveness' });
    await page.locator('[name="has_deviation"]').check();
    await submitAndWait(page, page.locator('.form-actions-sticky button[type="submit"]'));
    await page.getByRole('link', { name: 'Set correction or improvement', exact: true }).click();
    await save({ description: 'Adjust the configuration and repeat the test', owner: data.improvementOwner, due_date: data.due });
    await expect(page.getByText('Adjust the configuration and repeat the test', { exact: true })).toBeVisible();
    await page.screenshot({ path: '/artifacts/pdca-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.getByRole('heading', { name: 'Act and improve', exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBeTruthy();
    await page.screenshot({ path: '/artifacts/pdca-mobile.png', fullPage: true });
    expect(errors).toEqual([]);
  } finally {
    await context.tracing.stop({ path: '/artifacts/pdca-trace.zip' });
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
