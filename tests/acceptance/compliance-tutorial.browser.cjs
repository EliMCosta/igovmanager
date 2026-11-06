const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const phase = process.argv[2];
  const out = '/screenshots';
  const steps = phase === 'internal' ? [] : JSON.parse(fs.readFileSync(`${out}/steps.json`, 'utf8'));
  const browser = await chromium.launch();
  const context = await browser.newContext({ baseURL: setup.baseURL, locale: 'en-US', reducedMotion: 'reduce', viewport: { width: 1440, height: 1080 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  let persona;
  async function as(name) {
    persona = { bruno: 'bruno.governanca', diego: 'diego.arquiteto', carla: 'carla.conformidade', hugo: 'hugo.auditor' }[name];
    await context.addCookies([{ name: 'sessionid', value: setup.sessions[name], url: setup.baseURL }]);
  }
  async function fields(values, scope = page) {
    for (const [name, value] of Object.entries(values)) {
      const field = scope.locator(`[name="${name}"]`);
      if (await field.first().getAttribute('type') === 'radio') await field.and(scope.locator(`[value="${value}"]`)).check();
      else if (await field.evaluate(el => el.tagName === 'SELECT')) await field.selectOption(value);
      else await field.fill(value);
    }
  }
  const button = name => page.getByRole('button', { name, exact: true });
  async function submit(name) {
    await Promise.all([page.waitForNavigation(), button(name).click()]);
  }
  const link = name => page.getByRole('link', { name, exact: true });
  async function shot(title, text) {
    await page.evaluate(() => document.fonts.ready);
    await page.evaluate(() => { document.activeElement?.blur(); window.scrollTo(0, 0); });
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
    const image = `${String(steps.length + 1).padStart(2, '0')}.png`;
    await page.screenshot({ path: `${out}/${image}`, fullPage: true, animations: 'disabled' });
    steps.push({ title, text, persona, image });
    fs.writeFileSync(`${out}/steps.json`, JSON.stringify(steps, null, 2));
    console.log(`${steps.length}. ${title}`);
  }
  async function file(name, text, scope = page) {
    if (name === 'evidence-file') await scope.locator('[name="evidence-source"][value="file"]').check();
    await scope.locator(`[name="${name}"]`).setInputFiles({ name: 'training-evidence.txt', mimeType: 'text/plain', buffer: Buffer.from(text) });
  }
  async function evaluate(passed) {
    await link('Perform assessment').click();
    await fields({ result: passed ? 'CONFORMS' : 'PARTIAL', actual_maturity: passed ? '3' : '2',
      justification: passed ? 'New sample: ten authorized accounts, no excess permissions.' : 'Two of the ten sampled accounts have excess permissions.',
      'tests-0-result': passed ? 'PASS' : 'FAIL', 'tests-0-notes': passed ? '10/10 accounts authorized.' : '8/10 accounts authorized; two require correction.' });
    if (!passed) await fields({ risks: setup.risk });
    await page.getByText('Add evidence', { exact: true }).click();
    await fields({ 'evidence-title': passed ? 'New sample after correction' : 'Initial access sample' });
    await file('evidence-file', passed ? 'FICTITIOUS DATA: ten accounts authorized after the correction.' : 'FICTITIOUS DATA: two accounts with excess permissions.');
  }
  try {
    if (phase === 'internal') {
      await as('bruno');
      await page.goto(setup.campaignCreate);
      await fields({ name: 'Tutorial — initial assessment', starts_on: setup.today, due_date: setup.due, reviewer: setup.carla });
      await expect(page.locator('[data-control-picker]')).toContainText('DEMO-ACESSO');
      await shot('Create the campaign and check the assignees', 'In Compliance → Programs, open the program and start a campaign. For a single control, use “Evaluate this control” in the list of effective controls. Check the selected control, the initial owner / executor, the dates and Carla as reviewer. Click Create Campaign. The campaign generates the assessments with the corresponding assignments.');
      await submit('Create campaign');
      await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
      await page.locator('tbody a').filter({ hasText: 'DEMO-ACESSO' }).click();
      const assessmentURL = page.url();
      await as('diego');
      await page.reload();
      await evaluate(false);
      await shot('Assess, attach evidence and submit on the same screen', 'As Diego, open Perform assessment. Record the overall conclusion, maturity, justification and Pass or Fail for each test. In this example, choose Partially compliant and Fail; select DEMO-RISCO-01 in Linked risks. Open Add Evidence and enter a title and file. Click Save and submit. Any failed test requires at least one linked risk.');
      await Promise.all([page.waitForNavigation(), button('Save and submit').click()]);
      await expect(page).toHaveURL(assessmentURL);
      await as('carla');
      await page.reload();
      await page.getByText('Forward correction in this review', { exact: true }).click();
      await fields({ severity: 'HIGH', remediation_due_date: setup.due, action_title: 'Remove excess permissions', action_description: 'Review the two identified accounts and record proof.', action_owner: setup.diego, action_due_date: setup.due });
      await page.locator('[name="create_action"]').check();
      await shot('Review and forward the correction when approving', 'Carla checks tests, risks and evidence. In Forward correction in this review, she sets severity and deadline, ticks the action creation and enters the description, executor and deadline of the action. Click Validate assessment. The review remains independent; the partial result is preserved. When authorized and filled in, the forwarding and the first action are saved together with the approval.');
      await Promise.all([page.waitForNavigation(), button('Validate assessment').click()]);
      await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
      const findingURL = page.url();
      await expect(link('DEMO-RISCO-01 — Unauthorized access to systems and data')).toBeVisible();
      await shot('Check the already assigned finding and the created action', 'The finding receives the control owner and the risks linked in the assessment. Check Diego, DEMO-RISCO-01 and the action with its deadline. The owner is notified for awareness and resolution. The campaign completes automatically when all assessments are approved; this does not make the control compliant. Bruno monitors exposure and treatment in Management → Risks.');
      await as('diego');
      await page.reload();
      const completion = page.locator('form[action*="/move/COMPLETED/"]');
      await fields({ title: 'Proof of remediation', completion_notes: 'Excess permissions removed from both accounts.' }, completion);
      await file('file', 'FICTITIOUS DATA: permissions corrected on two accounts.', completion);
      await shot('Prove and complete the action in one operation', 'Carry out the correction outside the system. In the action form, enter the evidence title, attach the proof and describe the completion. Click Conclude action. Initiate action is optional. The original observation remains in the finding; effectiveness will be examined in the reassessment.');
      await completion.getByRole('button', { name: 'Conclude action', exact: true }).click();
      await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);
      await as('bruno');
      await page.reload();
      await link('Reevaluate this control').click();
      await expect(page.locator('[data-control-picker]')).toContainText('DEMO-ACESSO');
      await fields({ due_date: setup.due });
      await shot('Open the reassessment from the finding itself', 'Bruno uses Reevaluate this control. The system prepares another campaign with the corresponding control in the current baseline, name, start date and an eligible reviewer. Check the data, set the deadline and click Create Campaign. Previous results and evidence are not copied.');
      await submit('Create campaign');
      await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
      const campaignURL = page.url();
      await page.locator('tbody a').filter({ hasText: 'DEMO-ACESSO' }).click();
      await as('diego');
      await page.reload();
      await evaluate(true);
      await shot('Record new tests and new evidence', 'Diego tests a new sample after the correction. In this example, all tests pass, the overall conclusion is Compliant and the maturity is 3. Attach the new evidence and click Save and submit. If a failure remains, record it, adjust the conclusion and link the risks before submitting.');
      await Promise.all([page.waitForNavigation(), button('Save and submit').click()]);
      await as('carla');
      await page.reload();
      await shot('Approve the later situation while preserving history', 'Carla examines the new sample and the new tests and clicks Validate assessment. This assessment records the later situation. The partial assessment, its finding and the proof of the action remain in the history.');
      await Promise.all([page.waitForNavigation(), button('Validate assessment').click()]);
      await expect(link('Perform assessment')).toHaveCount(0);
      await page.goto(campaignURL);
      await page.getByText('Campaign administration', {exact: true}).click();
      await link('Export results').click();
      await fields({ format: 'BOTH' });
      await shot('Request PDF and CSV together from the campaign shortcut', 'In the reassessment campaign, open Campaign administration and use Export results. The campaign is already selected and identified by name. Choose PDF and CSV and click Generate report. The application queues both files and opens the list, which refreshes automatically during generation. The general path remains Compliance → Reports.');
      await submit('Generate report');
      await expect(page.locator('#report-results tbody tr')).toHaveCount(2);
      fs.writeFileSync(`${out}/state.json`, JSON.stringify({ findingURL }));
    } else if (phase === 'external') {
      await as('carla');
      await page.goto(setup.reports);
      const downloads = page.getByRole('link', {name: /^Download:/});
      await expect(downloads).toHaveCount(2);
      for (const downloadLink of await downloads.all()) {
        const response = await context.request.get(await downloadLink.getAttribute('href'));
        expect(response.status()).toBe(200);
        expect((await response.body()).length).toBeGreaterThan(100);
      }
      await shot('Download the files and view the records as auditor', 'When each file is ready, click Download. Both reports from this reassessment are embedded at the end of the guide. As Hugo, view assessments, findings and evidence with read permissions; the auditor profile receives no execution, forwarding or approval actions.');
      await as('hugo');
      await page.goto(JSON.parse(fs.readFileSync(`${out}/state.json`, 'utf8')).findingURL);
      await expect(link('Reevaluate this control')).toHaveCount(0);
      await expect(link('People responsible and deadlines')).toHaveCount(0);
      await expect(button('Conclude action')).toHaveCount(0);
      await as('carla');
      await page.goto(setup.auditCreate);
      await fields({ reference: 'DEMO-AUD-01', title: 'External access audit', audit_firm: 'Demo audit firm', scope: 'Authorization controls and periodic access review.', starts_on: setup.today, expected_report_on: setup.due });
      await shot('Register the external audit', 'Use this walkthrough only when there is an external audit. As Carla, in Compliance → Audit, register the program audit, reference, firm, scope, start date and expected report date. Click Save.');
      await submit('Save');
      await expect(page).toHaveURL(/\/external-audits\/[\w-]+\/(\?.*)?$/);
      const auditURL = page.url();
      await link('Record audit request').click();
      await fields({ reference: 'DEMO-DIL-01', title: 'Access sample request', request_text: 'Provide the list of accounts and current authorizations.', received_on: setup.today, response_due_date: setup.due, owner: setup.diego });
      await shot('Assign the diligence to the first line', 'Carla records the received request, the date, the deadline and Diego as the first-line owner. Click Save. The diligence then drives the next action and the next owner; the audit view gathers the pending items.');
      await submit('Save');
      await expect(page).toHaveURL(/\/diligences\/[\w-]+\/(\?.*)?$/);
      const diligenceURL = page.url();
      await as('diego');
      await page.reload();
      await fields({ title: 'Demo account list', direction: 'RESPONSE' });
      await file('file', 'FICTITIOUS DATA: ten accounts with current authorizations.');
      await submit('Register document');
      await fields({ response_text: 'We provide the list of accounts and current authorizations, as in the registered document.' });
      await shot('Prepare the response with supporting documents', 'Diego gathers the documents, enters title and file in Documents and evidence and clicks Register Document. He then drafts the response and uses Submit for second-line review. Preparation and review remain assigned to different people.');
      await submit('Submit for second-line review');
      await as('carla');
      await page.goto(auditURL);
      await expect(link('Review the answer')).toBeVisible();
      await shot('Use the pending list to reach the review', 'In the audit, Carla finds Pending and responsible, with the next step, owner and deadline. Click Review the answer to open the corresponding diligence section. Examine the documents and the response and click Approve reply when they are adequate. Return reply is an exception, with a recorded reason.');
      await link('Review the answer').click();
      await submit('Approve reply');
      await fields({ delivery_reference: 'PROTO-DEMO-DIL-001' });
      await shot('Record the external submission of the approved response', 'After approval, the next action is to record the external submission. Carla sends it through the applicable institutional channel and records the filing number or reference in Register external upload. This button records the submission; it does not automatically send a message to the external auditor. The filing numbers in this guide are fictitious.');
      await submit('Register external upload');
      await fields({ notes: 'Receipt confirmed on the demo filing; diligence fulfilled.' });
      await shot('Confirm receipt and close the audit request', 'Once fulfilled, Carla records the confirmation or the closing reason and clicks Close diligence. The history preserves the document, response version, review and filing. Without a recorded confirmation, the fulfillment walkthrough is not finished yet.');
      page.once('dialog', dialog => dialog.accept());
      await submit('Close audit request');
      await expect(button('Close audit request')).toHaveCount(0);
      await page.goto(auditURL);
      await link('Register report').first().click();
      await fields({ reference: 'DEMO-RPT-01', title: 'Final report — periodic access review', issued_on: setup.today, received_on: setup.today, response_due_date: setup.due });
      await file('file', 'TRAINING REPORT. Finding DEMO-FND-01: formalize the frequency of the access review.');
      await submit('Save');
      await expect(link('Original download')).toBeVisible();
      await shot('Register and preserve the original report received', 'Carla uses Register report in the audit, enters reference, title, issue date, receipt date and default response deadline and attaches the original file. Save and check the source integrity and the SHA-256. The document in this demo is fictitious; the original file received must be preserved in a real audit.');
      await link('Register finding').click();
      await fields({ reference: 'DEMO-FND-01', title: 'Formalize the periodic access review', description: 'The frequency of and responsibility for the review need to be formalized.', recommendation: 'Document the schedule and owners.', severity: 'MEDIUM', owner: setup.diego, response_due_date: setup.due, remediation_due_date: setup.due });
      await shot('Record the external finding and its owners individually', 'Use Register finding in the report. Preserve the audit observation and recommendation and enter severity, owner and the response and action deadlines. Click Save. Risk links for this external finding must be handled on the record itself; they are not inherited from the internal assessment in the previous example.');
      await submit('Save');
      const externalFindingURL = page.url();
      await fields({ risks: setup.risk });
      await submit('Register triage');
      await as('diego');
      await page.goto(externalFindingURL);
      await button('More actions').click();
      await link('Add action').click();
      await fields({ title: 'Formalize the review schedule', description: 'Define frequency, owners and expected evidence.', owner: setup.diego, due_date: setup.due });
      await shot('Link the risk and plan the action', 'In the finding, Carla selects DEMO-RISCO-01 and uses Register Triage. Diego, owner of the finding, opens Add action and describes the action, executor and deadline, reusing the finding\'s initial values. Save. The risk stays in the central register; the action will be tracked to completion, with evidence.');
      await submit('Save');
      await as('diego');
      await page.goto(externalFindingURL);
      await fields({ response_text: 'Management acknowledges the need and assigned formalizing the schedule to Diego, within the recorded deadline. The action remains in progress and will have its own proof.' });
      await shot('Submit the formal response to the finding', 'Diego prepares the management response, describing the position, the action, the owner and the deadline, and clicks Submit to second-line review. The response may record an ongoing commitment; do not declare a still-pending correction complete. Execution can be proven and completed as in step 5.');
      await submit('Submit to second-line review');
      await as('carla');
      await page.reload();
      await submit('Approve reply');
      await fields({ delivery_reference: 'PROTO-DEMO-FND-001' });
      await shot('Review the response and record its filing number', 'Carla examines the response and uses Approve reply. After sending it through the institutional channel, she enters the filing number and uses Register Upload. Review and submission recording are separate decisions and remain traceable. Sending does not change the observation or complete the action.');
      await submit('Register upload');
      await page.goto(auditURL);
      await button('More actions').click();
      await button('Close audit').click();
      const closeAudit = page.getByRole('region', {name: 'Close audit', exact: true});
      await expect(closeAudit).toBeVisible();
      await fields({ justification: 'Report received, diligence closed and formal response sent; the action stays tracked.' });
      await expect(button('Close audit')).toBeEnabled();
      await shot('Check the requirements for administrative closure', 'In the audit, Carla checks the received report, the closed diligence and the formal response sent. She opens More actions → Close audit, optionally records closure notes, and the Close audit button inside is enabled when the requirements are met. Pending and responsible keeps showing the open actions. Do not confuse the absence of administrative blockers with the effectiveness of the correction.');
      page.once('dialog', dialog => dialog.accept());
      await submit('Close audit');
      await expect(closeAudit).toHaveCount(0);
      await expect(page.locator('.detail-header-meta .ui-badge')).toHaveText('Closed');
      await expect(page.getByText('Formalize the review schedule', { exact: false })).toBeVisible();
      await shot('Keep tracking the correction after closing the audit', 'The audit is administratively closed and the pending action remains visible. Diego carries out and proves the action; Carla monitors fulfillment and Bruno keeps managing the risk. A later assessment of the related control proves effectiveness. Hugo views the history without performing management actions.');
      await as('hugo');
      await page.goto(diligenceURL);
      await expect(button('Register document')).toHaveCount(0);
      await expect(button('Approve reply')).toHaveCount(0);
    } else if (phase === 'document') {
      const requests = [];
      page.on('request', request => { if (/^https?:/.test(request.url())) requests.push(request.url()); });
      await page.goto('file:///screenshots/index.html');
      await expect(page.locator('article.step')).toHaveCount(23);
      await expect(page.locator('img')).toHaveCount(23);
      await page.locator('#expand').click();
      await page.locator('img').evaluateAll(images => Promise.all(images.map(image => { image.loading = 'eager'; return image.decode(); })));
      expect(await page.locator('img').evaluateAll(images => images.every(image => image.naturalWidth > 0))).toBeTruthy();
      for (const anchor of await page.locator('a[href^="#"]').all()) {
        expect(await page.locator(await anchor.getAttribute('href')).count()).toBe(1);
      }
      for (const ext of ['csv', 'pdf']) {
        const download = page.locator(`a[download$=".${ext}"]`);
        const href = await download.getAttribute('href');
        expect(Buffer.from(href.split(',')[1], 'base64').equals(fs.readFileSync(`${out}/${await download.getAttribute('download')}`))).toBeTruthy();
      }
      await page.locator('[data-step="1"]').check();
      await page.reload();
      await expect(page.locator('[data-step="1"]')).toBeChecked();
      await page.locator('#reset').click();
      await expect(page.locator('[data-step="1"]')).not.toBeChecked();
      await page.setViewportSize({ width: 390, height: 844 });
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
      expect(requests).toEqual([]);
      console.log('Offline tutorial: 23 images, anchors, downloads, checkmarks and mobile width verified.');
    } else {
      throw new Error(`Unknown phase: ${phase}`);
    }
    expect(errors).toEqual([]);
  } catch (error) {
    console.error(page.url(), await page.locator('main').innerText());
    await page.screenshot({path: `${out}/failure-${phase}.png`, fullPage: true});
    throw error;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
