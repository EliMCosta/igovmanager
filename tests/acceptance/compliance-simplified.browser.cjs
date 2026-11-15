const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');
const { dateTimeInForm, reveal, setLanguage } = require('./helpers');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: "en-US", timezoneId: setup.timeZone, baseURL: setup.baseURL, viewport: { width: 1440, height: 1080 } });
    const page = await context.newPage();
    page.setDefaultTimeout(9000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    async function useSession(value) {
      await context.addCookies([{ name: 'sessionid', value, url: setup.baseURL }]);
    }
    const nextAction = () => page.locator('.workflow-next-action a.ui-button');
    const button = name => page.getByRole('button', { name, exact: true });
    const addEvidence = async (title, contents) => {
      await page.getByText('Add evidence', { exact: true }).click();
      await page.locator('[name="evidence-title"]').fill(title);
      await page.locator('[name="evidence-source"][value="file"]').check();
      await page.locator('[name="evidence-file"]').setInputFiles({
        name: 'sample.txt', mimeType: 'text/plain', buffer: Buffer.from(contents),
      });
    };
    const submit = name => Promise.all([
      page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
      button(name).click(),
    ]);
    const moveRisk = async (status, reason, residual = {}) => {
      await page.goto(setup.riskEditURL);
      const values = { status, rationale: reason, ...residual };
      for (const [name, value] of Object.entries(values)) {
        const field = await reveal(page.locator(`[name="${name}"]`));
        if (name === 'status') await field.selectOption(value);
        else await field.fill(value);
      }
      await button('Save').click();
      await expect(page).toHaveURL(url => url.pathname === setup.riskDetailURL);
    };
    await useSession(setup.ownerSession);
    await page.goto(setup.detailURL);
    await nextAction().focus();
    await nextAction().press('Enter');
    await expect(page).toHaveURL(url => url.pathname === setup.executeURL);
    await page.locator('[name="result"]').selectOption(setup.partial);
    await page.locator('[name="actual_maturity"][value="2"]').check();
    await page.locator('[name="justification"]').fill('Improper permissions in the sample.');
    await page.locator('[name="tests-0-result"]').selectOption('FAIL');
    await page.locator('[name="tests-0-notes"]').fill('Two accounts need review.');
    await addEvidence('Initial sample', 'Two sampled accounts have unauthorized privileges.');
    await page.screenshot({ path: '/screenshots/assessment-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
    await page.screenshot({ path: '/screenshots/assessment-mobile.png', fullPage: true });
    await page.getByRole('button', { name: 'Save and submit', exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === setup.executeURL);
    await expect(page.locator('.assessment-submission')).toContainText('request risk triage');
    await page.getByText('Request risk triage', { exact: true }).click();
    await page.locator('[name="risk_triage_reason"]').fill('The assessor cannot identify the right record for these privileges.');
    await page.locator('[name="risk_triage_due_date"]').fill(setup.dueDate);
    await page.screenshot({ path: '/screenshots/risk-triage.png', fullPage: true });
    await submit('Save and submit');
    await expect(page).toHaveURL(url => url.pathname === setup.detailURL);
    await expect(page.getByRole('link', { name: 'Perform assessment', exact: true })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Open review', exact: true })).toHaveCount(0);
    await page.setViewportSize({ width: 1440, height: 1080 });
    await useSession(setup.reviewerSession);
    await page.reload();
    await page.getByRole('link', { name: 'Open review', exact: true }).click();
    await expect(page).toHaveURL(/#assessment-review$/);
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
    const triage = page.locator('#finding-risks').locator('..').locator('form');
    await expect(page.locator('#finding-risks').locator('..')).toContainText('Risk triage deadline');
    await triage.locator('[name="risks"]').selectOption(setup.risk);
    await triage.getByRole('button', { name: 'Save related risks', exact: true }).click();
    await expect(page.locator('#finding-risks').locator('..')).toContainText('Unauthorized privileged access');
    const decision = page.locator('#finding-disposition form');
    await expect(decision.locator('[name="action"] option:checked')).toHaveText('Review access');
    await expect(decision.locator('[name="decision"]')).toHaveValue('');
    await decision.locator('[name="decision"]').selectOption('CORRECT');
    await decision.locator('[name="rationale"]').fill('Carry out the action already registered during review.');
    const correctiveId = await decision.locator('[name="action"]').inputValue();
    await decision.getByRole('button', { name: 'Record decision', exact: true }).click();
    await expect(decision).toHaveCount(0);
    await page.goto(setup.riskTreatmentURL);
    const shared = page.locator('#treatment-share-action');
    await shared.locator('summary').click();
    await shared.locator('[name="finding_action"]').selectOption(correctiveId);
    await shared.getByRole('button', { name: 'Link corrective action', exact: true }).click();
    await expect(page.locator('main')).toContainText('Shared with the finding');
    await page.screenshot({ path: '/screenshots/shared-action.png', fullPage: true });
    await moveRisk('TREATING', 'The authorized risk treatment uses the corrective action from the finding.');
    await page.goto(findingURL);
    const completion = page.locator('form[action*="/move/COMPLETED/"]');
    await completion.locator('[name="title"]').fill('Proof of correction');
    await completion.locator('[name="file"]').setInputFiles({ name: 'correction.txt', mimeType: 'text/plain', buffer: Buffer.from('Permissions corrected') });
    await completion.locator('[name="completion_notes"]').fill('Accounts reviewed and corrected.');
    await completion.getByRole('button', { name: 'Conclude action', exact: true }).click();
    await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);
    await expect(page.getByText('Accounts reviewed and corrected.', { exact: false })).toBeVisible();
    const correctionAt = Date.now();
    await expect(page.locator('#finding-followup-title').locator('..')).toContainText('Awaiting verification');
    await page.screenshot({ path: '/screenshots/correction.png', fullPage: true });
    await nextAction().getByText('Reevaluate this control', { exact: true }).click();
    await expect(page.locator('[data-control-picker]')).toContainText(setup.controlCode);
    await page.locator('[name="due_date"]').fill(setup.dueDate);
    await page.getByRole('button', { name: 'Create campaign', exact: true }).click();
    await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
    const campaignURL = page.url();
    await page.locator('tbody a[href*="/assessments/"]').first().click();
    const retestURL = page.url();
    await page.getByRole('link', { name: 'Perform assessment', exact: true }).click();
    await page.locator('[name="result"]').selectOption('CONFORMS');
    await page.locator('[name="actual_maturity"][value="3"]').check();
    await page.locator('[name="justification"]').fill('The new sample matches the authorized roles.');
    await page.locator('[name="tests-0-result"]').selectOption('PASS');
    await addEvidence('General assessment sample', 'General proof for the control assessment.');
    await submit('Save and submit');
    await expect(page.locator('.assessment-submission')).toContainText('Record the procedure, sample');
    const corrected = dateTimeInForm(correctionAt, setup.timeZone);
    await page.locator('[name="retest-corrected_at"]').fill(corrected);
    await page.locator('[name="retest-tested_at"]').fill(corrected);
    await page.locator('[name="retest-result"]').selectOption('PASS');
    await page.locator('[name="retest-notes"]').fill('Retested the two reported accounts and eight other active accounts against the authorization register. The unauthorized privileges were absent.');
    await page.locator('[name="retest-evidence"]').selectOption({ label: 'General assessment sample' });
    await submit('Save and submit');
    await expect(page.locator('.assessment-submission')).toContainText('The retest must take place after the correction');
    await page.screenshot({ path: '/screenshots/retest-date-rejected.png', fullPage: true });
    await page.locator('[name="retest-tested_at"]').fill(dateTimeInForm(Date.now(), setup.timeZone));
    await page.locator('[name="retest-evidence"]').selectOption('');
    await addEvidence('Dated targeted retest log', 'Post-correction retest: both affected accounts have no unauthorized privileges; eight additional accounts match their role approvals.');
    await submit('Save and submit');
    await expect(page).toHaveURL(url => url.pathname === new URL(retestURL).pathname);
    await page.goto(findingURL);
    await expect(page.locator('#finding-followup-title').locator('..')).toContainText('Reassessment in progress');
    await useSession(setup.reviewerSession);
    await page.goto(retestURL);
    await expect(page.locator('[aria-labelledby="assessment-retest"]')).toContainText('Dated targeted retest log');
    await page.screenshot({ path: '/screenshots/retest-review.png', fullPage: true });
    await submit('Validate assessment');
    await page.goto(findingURL);
    await expect(page.locator('#finding-followup-title').locator('..')).toContainText('Correction verified');
    await expect(page.locator('[aria-labelledby="finding-verification"]')).toContainText('Dated targeted retest log');
    await useSession(setup.ownerSession);
    await moveRisk('MONITORING', 'The targeted retest passed. Access changes may reintroduce the exposure, so continue periodic review.', {
      residual_probability: '2', residual_impact: '3', next_review: setup.dueDate,
    });
    await expect(page.locator('.content-heading')).toContainText('In monitoring');
    await page.screenshot({ path: '/screenshots/risk-monitoring.png', fullPage: true });
    await page.goto(campaignURL);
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
    await expect(page.locator('[aria-labelledby="finding-verification"]')).toContainText('Dated targeted retest log');
    await setLanguage(page, 'pt-br');
    await expect(page.locator('#finding-followup-title').locator('..')).toContainText('Correção verificada');
    await page.screenshot({ path: '/screenshots/achado-verificado.png', fullPage: true });
    expect(errors).toEqual([]);
    console.log('Chromium: triage, shared action, targeted retest (including rejected submission), review, monitoring, exports and auditor view verified.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
