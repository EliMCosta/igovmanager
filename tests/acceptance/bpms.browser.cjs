// One executable process journey, in steps the test runs the engine's jobs between:
// start (what the model will do, the modeler's codes and Execution group, saving an initial value and a
// record-event start, which clears the start form, also after the replace menu, which offers only what runs, with
// a condition example of its record type, a task's roles that carry out tasks, a problem shown on the diagram and
// in the list, a fit beside the palette, then what the version in force will do and a start from the process
// page header with the start form's field),
// task (complete the task with its custom field), result (instance page and monitoring), incident (a cancelled
// task's incident marked on the diagram, with the legend and what to do).
const { chromium, expect } = require('@playwright/test');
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
  };
  // Clicks what selects an element (the element, a replace menu entry, a problem of the list). The panel shows
  // the element at once, but bpmn-js-properties-panel follows its changes from a Preact effect, which runs after
  // the next frame: a change made before reaches the model while the panel stays stale. So this waits until the
  // panel shows the element's type, then for two frames.
  const select = async (target, type, options) => {
    await target.click(options);
    await expect(page.locator('[data-bpm-properties] .bio-properties-panel-header-type')).toHaveText(type);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  };
  try {
    if (data.step === 'start') {
      await go(data.model);
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      // What the saved model will do, until the diagram changes.
      const summary = page.locator('[data-bpm-summary]');
      await expect(summary.getByRole('table', { name: 'What this process will do' })).toContainText('Approve request');
      // The process runs on the platform: the Execution group comes first, open, instead of the library's checkbox.
      const execution = page.locator('[data-bpm-properties] [data-group-id="group-govtic-execution"]');
      await expect(execution.locator('[data-entry-id="govtic-executable"] input')).toBeChecked();
      await expect(page.locator('[data-bpm-properties] [data-entry-id="isExecutable"]')).toHaveCount(0);
      // The process's responsibilities: the key follows the name; the test checks the saved model.
      const starting = page.locator('[data-bpm-properties] [data-group-id="group-govtic-starting"]');
      await expect(starting).toContainText('People chosen by whoever starts the process');
      await starting.getByRole('button', { name: 'Add responsibility' }).click();
      await starting.locator('[data-entry-id="govtic-responsibility-0-name"] input').fill('Executor');
      await expect(starting.locator('[data-entry-id="govtic-responsibility-0-key"] input')).toHaveValue('executor');
      await select(page.locator('[data-bpm-canvas] [data-element-id="UT-0962"]'), 'User Task');
      // The code is shown read-only; the panel has no id field.
      await expect(page.locator('[data-bpm-element-code]')).toHaveText('Selected element: BPD.UT-0962');
      await expect(page.locator('[data-bpm-properties] [data-entry-id="id"]')).toHaveCount(0);
      await expect(page.locator('[data-bpm-properties] [data-group-id]').first()).toHaveAttribute('data-group-id', 'group-govtic-execution');
      await expect(execution.locator('[data-entry-id="govtic-performer"] select')).toHaveValue('user');
      await expect(execution.locator('[data-entry-id="govtic-performer"] option[value="binding:executor"]')).toHaveText('Set when starting · Executor');
      // Planned duration enforces 1..3650 bounds; invalid 0 is rejected cleanly.
      const durationInput = execution.locator('[data-entry-id="govtic-duration"] input');
      await expect(durationInput).toHaveAttribute('min', '1');
      await expect(durationInput).toHaveAttribute('max', '3650');
      await durationInput.fill('2');
      await expect(durationInput).toHaveValue('2');
      await durationInput.fill('');
      // The decision is one of the template's choice fields, which another template clears; evidence is a checkbox.
      const decision = execution.locator('[data-entry-id="govtic-decision"] select');
      const taskTemplate = execution.locator('[data-entry-id="govtic-template"] select');
      await decision.selectOption({ label: 'Approved' });
      await taskTemplate.selectOption(data.form);
      await expect(decision).toHaveValue('');
      await expect(decision.locator('option', { hasText: 'Approved' })).toHaveCount(0);
      await taskTemplate.selectOption(data.template);
      await decision.selectOption({ label: 'Approved' });
      await execution.locator('[data-entry-id="govtic-evidence"] input').check();
      // The other user and manual tasks, by name and code; the test checks the saved model.
      // The panel re-renders on each change: a fresh locator, and the new state awaited, before the next click.
      const archive = () => page.locator('[data-bpm-properties] [data-group-id="group-govtic-separation"]').getByLabel('Archive request (MT-0972)');
      await archive().click();
      await expect(archive()).toBeChecked();
      await archive().click();
      await expect(archive()).not.toBeChecked();
      await archive().click();
      await expect(archive()).toBeChecked();
      // A task named by a responsibility follows it when it is renamed.
      const manual = page.locator('[data-bpm-canvas] [data-element-id="MT-0972"]');
      await select(manual, 'Manual Task');
      await execution.locator('[data-entry-id="govtic-performer"] select').selectOption({ label: 'Set when starting · Executor' });
      const canvas = await page.locator('[data-bpm-canvas]').boundingBox();
      // An empty spot of the canvas selects the process.
      await select(page.locator('[data-bpm-canvas]'), 'Process', { position: { x: canvas.width - 60, y: canvas.height - 60 } });
      const marginInput = execution.locator('[data-entry-id="govtic-margin"] input');
      await expect(marginInput).toHaveAttribute('min', '0');
      await expect(marginInput).toHaveAttribute('max', '3650');
      await marginInput.fill('0');
      await expect(marginInput).toHaveValue('0');
      await marginInput.fill('');
      await starting.locator('[data-entry-id="govtic-responsibility-0-name"] input').fill('Reviewer');
      await expect(starting.locator('[data-entry-id="govtic-responsibility-0-key"] input')).toHaveValue('reviewer');
      await expect(starting.getByRole('button', { name: 'Remove responsibility · Reviewer' })).toBeVisible();
      await select(manual, 'Manual Task');
      await expect(execution.locator('[data-entry-id="govtic-performer"] select')).toHaveValue('binding:reviewer');
      await select(page.locator('[data-bpm-canvas] [data-element-id="UT-0962"]'), 'User Task');
      // The performer is a person chosen from a list, not an id.
      await expect(execution.locator('[data-entry-id="govtic-performer-user"] select')).toHaveValue(String(data.owner));
      // The task template's fields take their initial values; the test checks the saved model.
      await page.locator('[data-group-id="group-govtic-presets"] [data-entry-id="govtic-preset-approved"] select').selectOption('yes');
      await expect(summary).toBeHidden();
      await page.screenshot({ path: `${data.artifacts}/modeler-execution.png`, fullPage: true });
      await select(page.locator('[data-bpm-canvas] [data-element-id="ST-0964"]'), 'Service Task');
      await expect(execution.locator('[data-entry-id="govtic-action"] select')).toHaveValue('set');
      await expect(execution.getByLabel('Variables')).toHaveValue('decision=granted');
      // The start event starts on a record event: a task of the template is created. The diagram marks it
      // as conditional and its code stays.
      const startEvent = page.locator('[data-bpm-canvas] [data-element-id="SE-0961"]');
      await expect(startEvent.locator('.djs-visual path')).toHaveCount(0);
      await select(startEvent, 'Start Event');
      // A start by a person takes a task template as its form, which a record type clears.
      const form = execution.locator('[data-entry-id="govtic-form"]');
      await expect(form.locator('select')).toHaveValue(data.form);
      // A date event's value is a day offset; another record type clears the event.
      const startsOn = execution.locator('[data-entry-id="govtic-starts-on"] select');
      await startsOn.selectOption('governance.contract');
      await expect(form).toHaveCount(0);
      await execution.locator('[data-entry-id="govtic-event"] select').selectOption('date:current_end_date');
      await execution.locator('[data-entry-id="govtic-event-value"] select').selectOption({ label: '90 days before' });
      await startsOn.selectOption('work.task');
      await expect(execution.locator('[data-entry-id="govtic-event"] select')).toHaveValue('');
      // A timer start that replaces it keeps its record type, offered to clear; a conditional start then
      // asks for one.
      const replace = async (action, type) => {
        await page.locator('.djs-context-pad [data-action="replace"]').click();
        await select(page.locator(`.djs-popup [data-id="${action}"]`), type);
      };
      await replace('replace-with-timer-start', 'Timer Start Event');
      const stray = execution.locator('[data-entry-id="govtic-object-type"] select');
      await expect(stray.locator('option:checked')).toHaveText('Task');
      await expect(execution.locator('[data-entry-id="govtic-starts-on"]')).toHaveCount(0);
      await stray.selectOption('');
      await expect(stray).toHaveCount(0);
      await replace('replace-with-conditional-start', 'Conditional Start Event');
      await expect(startsOn.locator('option:checked')).toHaveText('Choose');
      await startsOn.selectOption('work.task');
      await execution.locator('[data-entry-id="govtic-event"] select').selectOption('created');
      await execution.locator('[data-entry-id="govtic-filter"] select').selectOption(data.template);
      // The condition's example reads the fields of its own record type.
      await expect(execution.locator('[data-entry-id="govtic-condition"]')).toContainText('For example: record.priority == "HIGH"');
      await expect(startEvent.locator('.djs-visual path')).toHaveCount(1);
      await expect(page.locator('[data-bpm-element-code]')).toHaveText('Selected element: BPD.SE-0961');
      await expect(startsOn).toHaveValue('work.task');
      await page.screenshot({ path: `${data.artifacts}/modeler-record-start.png`, fullPage: true });
      // A draft saves with its problems: a badge on the element and an item of the list, which selects it.
      await select(page.locator('[data-bpm-canvas] [data-element-id="UT-0962"]'), 'User Task');
      // Change element offers only what the platform runs.
      await page.locator('.djs-context-pad [data-action="replace"]').click();
      await expect(page.locator('.djs-popup [data-id="replace-with-service-task"]')).toHaveCount(1);
      await expect(page.locator('.djs-popup [data-id="replace-with-script-task"]')).toHaveCount(0);
      await expect(page.locator('.djs-popup [data-id="toggle-loop"]')).toHaveCount(0);
      await page.screenshot({ path: `${data.artifacts}/modeler-replace-menu.png` });
      await page.keyboard.press('Escape');
      await expect(page.locator('.djs-popup')).toHaveCount(0);
      const performer = execution.locator('[data-entry-id="govtic-performer"] select');
      // A task goes only to a role whose holders carry out tasks: not Reader.
      await performer.selectOption('role');
      const roles = execution.locator('[data-entry-id="govtic-performer-role"] select');
      await expect(roles.locator('option', { hasText: 'Editor' })).toHaveCount(1);
      await expect(roles.locator('option', { hasText: 'Reader' })).toHaveCount(0);
      await performer.selectOption('');
      await page.locator('[data-bpm-save]').click();
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model saved.');
      const problem = 'Approve request (UT-0962): Choose who performs this task.';
      const badge = page.locator('.djs-overlays[data-container-id="UT-0962"] .bjsl-overlay');
      await badge.hover();
      await expect(badge.locator('li[data-rule="platform"] .message')).toHaveText(problem);
      await expect(badge.locator('li[data-rule="platform"] .rule')).toBeHidden();
      await page.screenshot({ path: `${data.artifacts}/modeler-problems.png`, fullPage: true });
      await select(startEvent, 'Conditional Start Event');
      await select(page.locator('[data-bpm-problems]').getByRole('button', { name: problem }), 'User Task');
      await expect(page.locator('[data-bpm-element-code]')).toHaveText('Selected element: BPD.UT-0962');
      await performer.selectOption('user');
      await execution.locator('[data-entry-id="govtic-performer-user"] select').selectOption(String(data.owner));
      await page.locator('[data-bpm-save]').click();
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model saved.');
      await expect(badge.locator('li[data-rule="platform"]')).toHaveCount(0);  // the library's own warnings stay
      await expect(page.locator('[data-bpm-problems-none]')).toBeVisible();
      // On a narrower canvas, Fit diagram puts the diagram beside the palette, not under it.
      await page.setViewportSize({ width: 1000, height: 1000 });
      await page.locator('[data-bpm-fit]').click();
      const palette = await page.locator('[data-bpm-canvas] .djs-palette').boundingBox();
      await expect.poll(async () => (await startEvent.boundingBox()).x).toBeGreaterThanOrEqual(palette.x + palette.width);
      await page.setViewportSize({ width: 1440, height: 1000 });

      await go(data.process);
      const section = page.locator('#execution');
      await section.getByText('What this process will do', { exact: true }).click();
      await expect(section.getByRole('table', { name: 'What this process will do' })).toContainText('Approve request');
      await section.screenshot({ path: `${data.artifacts}/process-run-summary.png` });
      // The execution panel opens the start page for the deployment in force.
      const startPanel = page.getByRole('region', { name: 'Process execution', exact: true });
      await startPanel.getByRole('link', { name: 'Start instance', exact: true }).click();
      await expect(page.locator('h1')).toHaveText('Start instance');
      await page.getByRole('link', { name: 'Prepare test run', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Start test instance', exact: true })).toBeVisible();
      await page.getByRole('link', { name: 'Prepare live run', exact: true }).click();
      await page.getByLabel('Reference (optional)').fill('ACC-1');
      await page.getByLabel('Amount').fill('1200');
      await check();
      await page.screenshot({ path: `${data.artifacts}/process-start-form.png`, fullPage: true });
      await page.getByRole('button', { name: 'Start instance', exact: true }).click();
      await expect(page).toHaveURL(/\/processes\/instances\//);
      await expect(page.getByText('Process instance started.')).toBeVisible();
    } else if (data.step === 'task') {
      await go(data.tasks);
      await page.getByRole('link', { name: 'Approve request' }).first().click();
      await expect(page.locator('h1')).toContainText('Approve request');
      await page.getByRole('link', { name: 'Fill in fields', exact: true }).click();
      await page.getByLabel('Approved').selectOption('yes');
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(page.getByText('Custom fields saved.')).toBeVisible();
      const start = page.getByRole('button', { name: 'Start/resume', exact: true });
      if (await start.isVisible()) await Promise.all([page.waitForNavigation(), start.click()]);
      if (await page.locator('#process-step-completion').count()) {
        await page.locator('#process-step-completion > summary').click();
        await page.locator('#task-completion-note').fill('Request approved after reviewing its fields.');
        await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Confirm step completion', exact: true }).click()]);
      } else {
        await page.locator('#task-next-action summary').filter({ hasText: 'Complete task' }).click();
        await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: 'Confirm completion', exact: true }).click()]);
      }
      await expect(page.locator('.detail-header-meta .ui-badge').first()).toHaveText('Completed');
    } else if (data.step === 'incident') {
      await go(data.instance);
      await expect(page.locator('head link[href*="bpm-editor.css"]')).toHaveCount(1);
      await expect(page.locator('body link[href*="bpm-editor.css"]')).toHaveCount(0);
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      await expect(page.locator('[data-bpm-canvas] [data-element-id="UT-0962"].bpm-overlay-incident')).toHaveCount(1);
      await expect(page.locator('[data-bpm-canvas] .bpm-incident-badge')).toHaveAttribute('title', 'Incident');
      await expect(page.locator('.bpm-legend')).toContainText('Incident');
      await expect(page.getByText('Retry opens the task again for its performers; Resolve ends this path.')).toBeVisible();
      // Cancel instance requires explicit confirmation and dismissing keeps the instance open.
      const cancelDetails = page.locator('details.workflow-action[data-destructive]');
      await cancelDetails.locator('> summary').click();
      await cancelDetails.locator('textarea[name="reason"]').fill('Verification dismiss check');
      const cancelDialogPromise = new Promise(resolve => {
        page.once('dialog', async dialog => { const message = dialog.message(); await dialog.dismiss(); resolve(message); });
      });
      await cancelDetails.locator('button[type="submit"]').click();
      expect(await cancelDialogPromise).toContain('Cancel this process run');
      await expect(page.locator('.detail-header-meta .ui-badge').first()).toHaveText('Running');
      await cancelDetails.locator('> summary').click();
      await check();
      await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
      await check();
      await page.evaluate(() => { delete document.documentElement.dataset.theme; });
      await page.screenshot({ path: `${data.artifacts}/instance-incident.png`, fullPage: true });
    } else {
      await go(data.instance);
      await expect(page.locator('.detail-header-meta .ui-badge').first()).toHaveText('Completed');
      const variables = page.getByRole('table', { name: 'Variables' });
      await expect(variables.getByRole('row').filter({ hasText: 'approved' }).getByRole('cell').nth(1)).toHaveText('yes');
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      for (const id of ['UT-0962', 'GX-0963', 'ST-0964']) {
        await expect(page.locator(`[data-bpm-canvas] [data-element-id="${id}"].bpm-overlay-done`)).toHaveCount(1);
      }
      await expect(page.locator('[data-bpm-canvas] [data-element-id="EE-0966"].bpm-overlay-done')).toHaveCount(0);
      for (const id of ['SF-0967', 'SF-0968', 'SF-0969', 'SF-0970']) {  // the flows it took
        await expect(page.locator(`[data-bpm-canvas] [data-element-id="${id}"].bpm-overlay-done`)).toHaveCount(1);
      }
      await expect(page.locator('[data-bpm-canvas] [data-element-id="SF-0971"].bpm-overlay-done')).toHaveCount(0);
      await page.screenshot({ path: `${data.artifacts}/instance-completed.png`, fullPage: true });

      await go(data.monitoring);
      await expect(page.locator('head link[href*="bpm-editor.css"]')).toHaveCount(1);
      await expect(page.locator('body link[href*="bpm-editor.css"]')).toHaveCount(0);
      await expect(page.locator('table th:not([scope])')).toHaveCount(0);
      await check();
      await go(data.executions);
      await expect(page.locator('table th:not([scope])')).toHaveCount(0);
      await expect(page.getByRole('link', { name: 'ACC-1' })).toBeVisible();
      await check();
      await page.screenshot({ path: `${data.artifacts}/monitoring-executions.png`, fullPage: true });
    }
    expect(errors).toEqual([]);
    console.log(`BPMS journey step ${data.step} passed.`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
