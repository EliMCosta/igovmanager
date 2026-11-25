// A simplified process from its page: created with "Define steps now", three steps with a fork typed in the
// steps editor (its diagram drawn from the saved steps), then published by its owner, who sees the version
// in force under Versions.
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
  const check = async () => {
    const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
    expect(report.violations.map(v => ({ id: v.id, targets: v.nodes.map(n => n.target) }))).toEqual([]);
  };
  // Sectioned forms show one section at a time: open the one holding the field first.
  const reveal = async field => {
    const id = await field.evaluate(element => {
      const section = element.closest('.form-section[hidden]');
      return section ? section.querySelector('[id$="_section"]').id : null;
    });
    if (id) await page.locator(`[data-form-sections-nav] a[href="#${id}"]`).click();
    return field;
  };
  const fill = async (id, value) => (await reveal(page.locator(`#${id}`))).fill(value);
  const choose = async (id, value) => (await reveal(page.locator(`#${id}`))).selectOption(String(value), { force: true });
  try {
    await page.goto(new URL(data.create, data.base).href);
    await fill('id_code', 'LOAN');
    await fill('id_name', 'Equipment loan');
    await fill('id_description', 'Lending equipment to staff');
    await fill('id_purpose', 'Lend equipment within two days');
    await choose('id_category', data.category);
    await choose('id_unit', data.unit);
    await choose('id_owner', data.owner);
    await choose('id_criticality', 'MEDIUM');
    await choose('id_lifecycle', 'PLANNED');
    await fill('id_inputs', 'Request');
    await fill('id_outputs', 'Loan');
    await fill('id_next_review', data.review);
    await expect(await reveal(page.locator('#id_define_steps'))).toBeChecked();
    await submitAndWait(page, page.locator('form button[type=submit]').last(), { timeout: 30000 });

    // The steps editor opens on the simplified edit's draft: one step, named after the process.
    await expect(page.locator('h1')).toHaveText('Steps of Equipment loan');
    await expect(page.locator('head link[href*="bpm-editor.css"]')).toHaveCount(1);
    await expect(page.locator('body link[href*="bpm-editor.css"]')).toHaveCount(0);
    await expect(page.locator('#id_steps-0-name')).toHaveValue('Equipment loan');
    await check();
    await page.locator('#id_steps-0-name').fill('Receive request');
    await page.locator('#id_steps-0-duration').fill('1');
    await page.locator('#id_steps-1-name').fill('Check stock');
    await page.locator('#id_steps-1-performer').selectOption('starter');
    await page.locator('#id_steps-1-predecessors').fill('1');
    await page.locator('#id_steps-2-name').fill('Reserve item');
    await page.locator('#id_steps-2-performer').selectOption('owner');
    await page.locator('#id_steps-2-predecessors').fill('1');
    await page.locator('#id_steps-2-due_days').fill('3');
    // Rows for eight steps; Add step adds a ninth, left empty (ignored).
    await expect(page.locator('#id_steps-7-name')).toBeVisible();
    await page.getByRole('button', { name: 'Add step' }).click();
    await expect(page.locator('#id_steps-8-name')).toBeVisible();
    await expect(page.locator('[name="steps-TOTAL_FORMS"]')).toHaveValue('9');
    await expect(page.locator('#steps-8-legend')).toContainText('Step 9');
    // Dynamic Add responsibility adds a row whose performer option can be bound to a step in a single save.
    await expect(page.locator('[name="responsibilities-TOTAL_FORMS"]')).toHaveValue('1');
    await page.getByRole('button', { name: 'Add responsibility' }).click();
    await expect(page.locator('[name="responsibilities-TOTAL_FORMS"]')).toHaveValue('2');
    await expect(page.locator('#id_responsibilities-1-name')).toBeVisible();
    await page.locator('#id_responsibilities-1-name').fill('QA/QC');
    await page.locator('#id_steps-2-performer').selectOption('binding:qaqc');
    await submitAndWait(page, page.getByRole('button', { name: 'Save', exact: true }), { timeout: 30000 });
    await expect(page.locator('.ui-alert-success, [data-message]').first()).toContainText('Steps saved.');
    await expect(page.locator('#id_steps-2-predecessors')).toHaveValue('1');
    await expect(page.locator('#id_responsibilities-0-name')).toHaveValue('QA/QC');
    await expect(page.locator('#id_steps-2-performer')).toHaveValue('binding:qaqc');
    // The diagram of the saved steps, with its fork.
    await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
    await expect(page.locator('[data-bpm-canvas] .djs-element[data-element-id^="GP-"], [data-bpm-canvas] [data-element-id*="Gateway"]').first()).toBeAttached();
    await page.screenshot({ path: `${data.artifacts}/steps-editor.png`, fullPage: true });

    // The process page: the steps under Model, then Publish under Versions.
    await page.getByRole('link', { name: 'Back to process' }).click();
    const model = page.locator('#model');
    await expect(model.getByRole('table')).toContainText('Check stock');
    await expect(model.getByRole('table')).toContainText('Reserve item');
    await check();
    const versions = page.locator('#versions');
    await submitAndWait(page, versions.getByRole('button', { name: 'Publish' }), { timeout: 30000 });
    await expect(page.locator('main')).toContainText('is in force.');
    await expect(versions.locator('dl')).toContainText('Published by the owner');
    await expect(versions.getByRole('button', { name: 'Publish' })).toHaveCount(0);
    await expect(page.locator('#model')).toContainText('in force.');
    await page.screenshot({ path: `${data.artifacts}/process-page.png`, fullPage: true });
    expect(errors).toEqual([]);
  } catch (error) {
    await page.screenshot({ path: `${data.artifacts}/failure.png`, fullPage: true });
    console.log(page.url());
    throw error;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
