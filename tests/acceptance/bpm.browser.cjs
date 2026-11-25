const { chromium, expect } = require('@playwright/test');
const { submitAndWait } = require('./helpers.js');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'en-US' });
  await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const go = async path => {
    const response = await page.goto(new URL(path, data.base).href);
    expect(response.status()).toBe(200);
    await expect(page.locator('h1')).toBeVisible();
  };
  const check = async () => {
    const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
    expect(report.violations.map(v => ({ id: v.id, targets: v.nodes.map(n => n.target) }))).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  };
  try {
    await go(data.model);
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
    // Stylesheet loads in <head>, never in <body>; properties region and toolbar controls expose accessible state.
    await expect(page.locator('head link[href*="bpm-editor.css"]')).toHaveCount(1);
    await expect(page.locator('body link[href*="bpm-editor.css"]')).toHaveCount(0);
    await expect(page.locator('[data-bpm-properties]')).toHaveAttribute('role', 'region');
    const toolsBtn = page.locator('[data-bpm-tools]');
    await expect(toolsBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(toolsBtn).toHaveAttribute('aria-expanded', 'true');
    await toolsBtn.click();
    await expect(toolsBtn).toHaveAttribute('aria-pressed', 'false');
    await toolsBtn.click();
    await expect(toolsBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('[data-bpm-undo]')).toBeDisabled();
    await expect(page.locator('[data-bpm-redo]')).toBeDisabled();
    await expect(page.locator('[data-bpm-zoom="1.25"]')).toBeVisible();
    await expect(page.locator('[data-bpm-zoom="0.8"]')).toBeVisible();
    // Capture initial saved XML before interactive editor tests.
    await page.getByText('Edit BPMN source without dragging', { exact: true }).click();
    const xml = await page.locator('[data-bpm-source]').inputValue();
    await page.getByText('Edit BPMN source without dragging', { exact: true }).click();
    // Elements carry readable codes; the panel shows no editable id, the context area the full code.
    await page.locator('[data-bpm-canvas] [data-element-id="T-0003"]').click();
    await expect(page.locator('[data-bpm-context]')).toHaveAttribute('href', /element=T-0003/);
    await expect(page.locator('[data-bpm-element-code]')).toHaveText('Selected element: BPM.T-0003');
    await expect(page.locator('[data-bpm-properties] [data-entry-id="name"]')).toHaveCount(1);
    await expect(page.locator('[data-bpm-properties] [data-entry-id="id"]')).toHaveCount(0);
    // Visual edits sync into the XML source textarea, support Undo/Redo, and prompt before dirty import.
    const nameField = page.locator('[data-bpm-properties] [data-entry-id="name"] textarea, [data-bpm-properties] [data-entry-id="name"] input').first();
    if (!(await nameField.isVisible())) {
      await page.locator('[data-bpm-properties] [data-group-id="group-general"] .bio-properties-panel-group-header').click();
    }
    await nameField.fill('Visual sync check');
    await expect(page.locator('[data-bpm-undo]')).toBeEnabled();
    await page.getByText('Edit BPMN source without dragging', { exact: true }).click();
    await expect(page.locator('[data-bpm-source]')).toHaveValue(/Visual sync check/);
    await page.locator('[data-bpm-undo]').click();
    await expect(page.locator('[data-bpm-redo]')).toBeEnabled();
    await expect(page.locator('[data-bpm-source]')).not.toHaveValue(/Visual sync check/);
    await page.locator('[data-bpm-redo]').click();
    await expect(page.locator('[data-bpm-source]')).toHaveValue(/Visual sync check/);
    // Dirty import asks for confirmation and resets input value so re-importing the same file works.
    const importDialogPromise = new Promise(resolve => {
      page.once('dialog', async dialog => { const message = dialog.message(); await dialog.dismiss(); resolve(message); });
    });
    await page.locator('[data-bpm-import]').setInputFiles({ name: 'sample.bpmn', mimeType: 'application/xml', buffer: Buffer.from(xml) });
    expect(await importDialogPromise).toContain('Replace the unsaved diagram');
    await expect(page.locator('[data-bpm-import]')).toHaveValue('');
    // Ctrl+S saves dirty diagram changes.
    await page.locator('[data-bpm-canvas]').focus();
    await page.keyboard.press('Control+s');
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model saved.');
    // A hand-typed id is recoded by the server, and the editor shows the coded model it returns.
    await page.locator('[data-bpm-source]').fill(xml.replaceAll('Case handling', 'Handle cases with accessible keyboard controls')
      .replace('</process>', '<task id="Activity_typed" name="Typed" /></process>'));
    await page.getByRole('button', { name: 'Apply XML to diagram', exact: true }).click();
    await expect(page.locator('[data-bpm-save]')).toBeEnabled();
    await page.locator('[data-bpm-save]').click();
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model saved.');
    await expect(page.locator('[data-bpm-source]')).toHaveValue(/<task id="T-0007" name="Typed"/);
    await page.getByText('Edit BPMN source without dragging', { exact: true }).click();
    await check();
    // Dark theme contrast & axe check on modeler + properties panel.
    await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    await check();
    await page.evaluate(() => { delete document.documentElement.dataset.theme; });
    await page.screenshot({ path: `${data.artifacts}/model-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await check();
    await page.keyboard.press('Tab');
    expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
    await page.screenshot({ path: `${data.artifacts}/model-mobile.png`, fullPage: true });
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.evaluate(() => { document.documentElement.style.zoom = '2'; });
    await check();
    await page.evaluate(() => { document.documentElement.style.zoom = ''; });
    const stale = await context.newPage();
    await stale.goto(new URL(data.model, data.base).href);
    await expect(stale.locator('[data-bpm-status]')).toHaveText('Model ready.');
    await page.getByText('Edit BPMN source without dragging', { exact: true }).click();
    await page.locator('[data-bpm-source]').fill(xml.replaceAll('Case handling', 'Latest accepted draft edit'));
    await page.locator('[data-bpm-save]').click();
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model saved.');
    await stale.getByText('Edit BPMN source without dragging', { exact: true }).click();
    await stale.locator('[data-bpm-source]').fill(xml.replaceAll('Case handling', 'Stale draft must remain local'));
    await stale.locator('[data-bpm-save]').click();
    await expect(stale.locator('[data-bpm-status]')).toContainText('Another editor saved');
    await expect(stale.locator('[data-bpm-source]')).toHaveValue(/Stale draft must remain local/);
    await stale.screenshot({ path: `${data.artifacts}/stale-save.png`, fullPage: true });
    await stale.close();
    for (const key of ['cycle', 'edit', 'workspace', 'referral']) {
      await go(data[key]);
      if (key === 'cycle') {
        await expect(page.locator('#decision-cancel button[value="cancel"]')).toHaveAttribute('data-confirm', /.+/);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await check();
      await page.screenshot({ path: `${data.artifacts}/${key}-desktop.png`, fullPage: true });
      await page.setViewportSize({ width: 390, height: 844 });
      await check();
    }
    await page.setViewportSize({ width: 1440, height: 1000 });
    await go(data.model);
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Submit saved model for review', exact: true }).click()]);
    await expect(page).toHaveURL(url => url.pathname === data.cycle);
    const reviewContext = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'en-US' });
    await reviewContext.addCookies([{ name: 'sessionid', value: data.reviewerSession, url: data.base }]);
    const review = await reviewContext.newPage();
    await review.goto(new URL(data.model, data.base).href);
    await review.locator('[name=evidence]').fill('Independent process review with owner evidence');
    await Promise.all([review.waitForNavigation(), review.getByRole('button', { name: 'Approve model', exact: true }).click()]);
    await expect(review).toHaveURL(url => url.pathname === data.cycle);
    await go(data.cycle);
    await page.getByRole('link', { name: 'TO BE v1', exact: true }).click();
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
    await page.getByText('Compare with AS IS baseline', { exact: true }).click();
    await expect(page.locator('[data-bpm-baseline] .djs-container')).toBeVisible();
    await check();
    await page.screenshot({ path: `${data.artifacts}/baseline-comparison.png`, fullPage: true });
    // The fixture created the delivery task referral; it is an unlinked plain task, which runs free of the planning gate.
    const futureModel = new URL(page.url()).pathname;
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Submit saved model for review', exact: true }).click()]);
    await review.goto(new URL(futureModel, data.base).href);
    await review.locator('[name=evidence]').fill('Implementation scope independently reviewed');
    await Promise.all([review.waitForNavigation(), review.getByRole('button', { name: 'Approve model', exact: true }).click()]);
    await go(data.cycle);
    await expect(page.locator('.workflow-next-action')).toContainText('Complete the delivery work required before adoption');
    const taskLink = page.locator('main a[href*="/tasks/"]').first();
    await taskLink.click();
    const taskStatus = page.locator('.detail-header-meta .ui-badge');
    await submitAndWait(page, page.getByRole('button', { name: /^(Start work|Start\/resume)$/ }), { timeout: 30000 });
    await expect(taskStatus).toHaveText('In progress');
    if (await page.locator('#process-step-completion').count()) {
      await page.locator('#process-step-completion > summary').click();
      await page.locator('#task-completion-note').fill('Delivery completed and independently checked.');
      await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Confirm step completion', exact: true }).click()]);
    } else {
      await page.locator('#task-next-action summary').filter({ hasText: 'Complete task' }).click();
      await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Confirm completion', exact: true }).click()]);
    }
    await expect(taskStatus).toHaveText('Completed');
    await go(data.cycle);
    // Adoption is the owner's next action: its decision is already open.
    await expect(page.locator('#decision-adopt')).toHaveAttribute('open', '');
    const adopt = page.locator('form').filter({ has: page.locator('button[value="adopt"]') });
    await adopt.getByLabel('Evidence or decision reason').fill('Owner accepted the delivered procedure');
    await submitAndWait(page, adopt.getByRole('button', { name: 'Accept and adopt TO BE', exact: true }), { timeout: 30000 });
    await expect(page).toHaveURL(url => url.pathname === data.cycle);
    await expect(page.locator('.workflow-current-stage')).toContainText('Measure results');
    if (await page.locator('.workflow-roadmap').getAttribute('open') === null) {
      await page.locator('.workflow-roadmap > summary').click();
    }
    await expect(page.getByRole('list', { name: 'Improvement stages' }).locator('[aria-current="step"]')).toContainText('Measure results');
    await review.goto(new URL(data.cycle, data.base).href);
    await expect(review.locator('#decision-verify')).toHaveAttribute('open', '');
    const verify = review.locator('form').filter({ has: review.locator('button[value="verify"]') });
    await verify.getByLabel('Evidence or decision reason').fill('Observed response times meet the agreed outcome');
    await verify.getByLabel('Observed outcome').selectOption('EFFECTIVE');
    await submitAndWait(review, verify.getByRole('button', { name: 'Record effectiveness review', exact: true }), { timeout: 30000 });
    await expect(review.getByRole('heading', { name: 'Effective', exact: true })).toBeVisible();
    await go(data.cycle);
    await check();
    await page.screenshot({ path: `${data.artifacts}/reviewed-cycle.png`, fullPage: true });
    await page.getByRole('link', { name: 'Start follow-up with current baseline', exact: true }).click();
    await submitAndWait(page, page.getByRole('button', { name: 'Save', exact: true }), { timeout: 30000 });
    await expect(page.getByText('Design TO BE', { exact: false }).first()).toBeVisible();
    await reviewContext.close();
    expect(errors).toEqual([]);
    console.log('BPM editor, keyboard XML workflow, stale saves, responsive views and axe checks passed.');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
