const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('node:fs');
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
  };
  const control = async name => {
    const input = page.locator(`[name=${name}]`);
    const section = input.first().locator('xpath=ancestor::*[contains(concat(" ", normalize-space(@class), " "), " form-section ")][1]');
    if (!(await input.first().isVisible()) && await section.count()) {
      const target = await section.locator('h2[id], summary[id]').first().getAttribute('id');
      const link = page.locator(`[data-form-sections-nav] a[href="#${target}"]`);
      if (await link.count()) await link.click();
      else if (await section.locator('summary').count()) await section.locator('summary').click();
    }
    return input;
  };
  const openFilters = async () => {
    const filters = page.locator('details.filter-options');
    if (await filters.getAttribute('open') === null) await filters.locator(':scope > summary').click();
  };
  const check = async name => {
    const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze();
    expect(report.violations.map(item => ({ id: item.id, targets: item.nodes.map(node => node.target) }))).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: `${data.artifacts}/${name}.png`, fullPage: true });
  };
  try {
    if (data.phase === 'link') {
      await go(data.list);
      await expect(page.locator('[data-platform-process]')).toHaveCount(54);
      await expect(page.locator('[data-platform-category]')).toHaveCount(7);
      await expect(page.getByText('No processes found.', { exact: true })).toHaveCount(0);
      const category = page.locator('[data-platform-category]').first();
      await expect(category).not.toHaveAttribute('open');
      await expect(page.locator('#platform-processes-heading .ui-badge')).toHaveText('Read only');
      await category.locator('summary').focus();
      await page.keyboard.press('Enter');
      await expect(category).toHaveAttribute('open', '');
      await page.keyboard.press('Enter');
      await expect(category).not.toHaveAttribute('open');
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`managed-processes-${width}`);
        if (width === 390) await page.screenshot({ path: `${data.artifacts}/managed-processes-mobile-viewport.png` });
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      // Select filters, then explicitly apply them; selection alone keeps the current list.
      await openFilters();
      const original = page.url();
      await page.getByRole('combobox', {name:'Origin',exact:true}).fill('Organization');
      await page.getByRole('option',{name:'Organization',exact:true}).click();
      await expect(page.locator('#list-filter-origin')).toHaveValues(['organization']);
      expect(page.url()).toBe(original);
      await Promise.all([page.waitForURL(/origin=organization/),page.getByRole('button',{name:'Apply filters',exact:true}).click()]);
      await expect(page.locator('[data-platform-process]')).toHaveCount(0);
      await expect(page.getByText('No processes found.', { exact: true })).toBeVisible();
      await openFilters();
      const origin = page.getByRole('combobox', {name:'Origin',exact:true});
      await origin.press('Backspace');
      await expect(page.locator('#list-filter-origin')).toHaveValues([]);
      await origin.fill('iGovManager');
      await page.getByRole('option',{name:'iGovManager',exact:true}).click();
      await Promise.all([page.waitForURL(/origin=platform/),page.getByRole('button',{name:'Apply filters',exact:true}).click()]);
      await page.getByRole('searchbox', { name: 'Search', exact: true }).fill('GOVTIC-1.1.1');
      await openFilters();
      await Promise.all([page.waitForURL(/q=GOVTIC-1\.1\.1/),page.getByRole('button',{name:'Apply filters',exact:true}).click()]);
      await expect(page.locator('[data-platform-process]')).toHaveCount(1);
      await expect(page.locator('[data-platform-process]')).toBeVisible();
      await check('managed-processes-filtered');
      await page.locator('[data-platform-process] a').click();
      await expect(page.getByText('Read only', { exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Edit', exact: true })).toHaveCount(0);
      const referenceSteps = page.locator('#reference-steps');
      const instruction = referenceSteps.getByText('Validate the source, content and designated reviewer before submission.', {exact:true});
      await expect(instruction).toHaveCount(1);
      await expect(referenceSteps.getByRole('link', {name:/GOVTIC-1\.1\.1\.2 · Submit revision/})).toBeVisible();
      await expect(referenceSteps.getByRole('link', {name:/GOVTIC-1\.1\.1\.2\.1 · Submit revision/})).toBeVisible();
      for (const width of [320, 390, 1440]) {
        await page.setViewportSize({width, height:1000});
        await instruction.scrollIntoViewIfNeeded();
        await page.evaluate(() => scrollBy({top:-160,behavior:'instant'}));
        await page.screenshot({path:`${data.artifacts}/guiding-outline-${width}.png`});
        await page.evaluate(() => scrollTo({top:0,behavior:'instant'}));
        await check(`guiding-reference-${width}`);
      }
      await page.setViewportSize({width:1440,height:1000});
      await go(data.reference);
      await check('catalog-desktop');
      await expect(page).toHaveURL(/origin=platform/);
      await expect(page.getByRole('searchbox', { name: 'Search', exact: true })).toBeVisible();
      await page.getByRole('searchbox', { name: 'Search', exact: true }).fill('indicator measurements');
      await openFilters();
      await Promise.all([page.waitForURL(/q=indicator\+measurements/),page.getByRole('button',{name:'Apply filters',exact:true}).click()]);
      await page.getByRole('link', { name: /Record and approve indicator measurements/ }).click();
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`reference-${width}`);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await check('reference-enlarged');
      await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
      await page.getByRole('button', { name: 'Zoom in', exact: true }).focus();
      await page.keyboard.press('Enter');
      await page.getByRole('button', { name: 'Fit diagram', exact: true }).click();
      for (const [label, extension] of [['Download BPMN', '.bpmn'], ['Export SVG', '.svg']]) {
        const downloading = page.waitForEvent('download');
        await page.getByRole(label === 'Export SVG' ? 'button' : 'link', { name: label, exact: true }).click();
        const download = await downloading;
        expect(download.suggestedFilename()).toContain(extension);
        expect(fs.statSync(await download.path()).size).toBeGreaterThan(1000);
      }
      const referenceUrl = page.url();
      // Even single-task activities have a real drill-down, available from the graph and keyboard.
      await page.locator('[data-element-id="Activity_submit"] .djs-hit').click();
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      await expect(page.getByRole('heading', { name: 'Submit measurement', exact: true }).first()).toBeVisible();
      await check('single-task-activity');
      const taskLink = page.locator('#reference-steps a').first();
      await taskLink.focus();
      await page.keyboard.press('Enter');
      await expect(page.getByText('Documented performer', { exact: true })).toBeVisible();
      await expect(page.getByText('Completion evidence', { exact: true })).toBeVisible();
      await check('individual-task');
      await page.setViewportSize({ width: 390, height: 1000 });
      await check('individual-task-mobile');
      await page.setViewportSize({ width: 1440, height: 1000 });
      await go(referenceUrl);
      await page.route('**/vendor/bpm-viewer.js', route => route.abort());
      await page.reload();
      await expect(page.getByRole('heading', { name: 'Activities and tasks', exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Download BPMN', exact: true })).toBeVisible();
      await page.unroute('**/vendor/bpm-viewer.js');
      await go(referenceUrl);
      await expect(page.getByRole('link', { name: 'Adopt into my unit', exact: true })).toHaveCount(0);
      await go(data.indicators);
      await page.getByRole('link', {name:'Help for this page', exact:true}).click();
      const help = page.getByRole('dialog', {name:'Help for this page', exact:true});
      const documentation = help.locator('details').filter({ has: page.locator('summary', { hasText: 'Workflows for this feature' }) });
      await documentation.locator('summary').focus();
      await page.keyboard.press('Enter');
      await expect(documentation.getByRole('link', { name: 'Record and approve indicator measurements', exact: true })).toBeVisible();
      await check('feature-workflows');
      await help.getByRole('button', {name:'Close', exact:true}).click();
      await go(data.create);
      for (const [name, value] of Object.entries({ code: 'ORG-MEASURES', name: 'Organizational measurements', description: 'Monitor organizational results', purpose: 'Improve service outcomes', inputs: 'Evidence', outputs: 'Reviewed measurements', next_review: '2027-10-10' })) {
        await (await control(name)).fill(value);
      }
      await (await control('category')).selectOption({ index: 1 });
      await (await control('unit')).selectOption(data.unit);
      await (await control('owner')).selectOption(data.owner);
      await (await control('define_steps')).uncheck();
      await (await control('workflow_keys')).and(page.locator('[value="measurement-approval"]')).check();
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`process-form-${width}`);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.locator('.form-actions-sticky button[type=submit]').click();
      // Without "Define steps now" no light steps cycle opens: the measurement below starts the improvement.
      await expect(page.getByRole('heading', { name: 'Organizational measurements', exact: true })).toBeVisible();
      await expect(page.locator('#supporting-workflows').getByRole('link', { name: /Record and approve indicator measurements/ })).toBeVisible();
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`process-links-${width}`);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      const processId = new URL(page.url()).pathname.match(/processes\/([^/]+)\/$/)[1];
      const processUrl = page.url();
      await page.getByRole('button',{name:'More actions',exact:true}).click();
      await expect(page.getByRole('link', { name: 'Edit', exact: true })).toBeVisible();
      await page.getByRole('link', { name: 'Edit', exact: true }).click();
      await expect(await control('name')).toHaveValue('Organizational measurements');
      await go(`${data.list}?lifecycle=`);
      await expect(page.getByRole('link', { name: 'Organizational measurements', exact: true })).toBeVisible();
      await expect(page.locator('[data-platform-process]')).toHaveCount(54);
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`managed-processes-mixed-${width}`);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await go(processUrl);
      await page.locator('#monitoring').getByRole('link', { name: 'Add indicator', exact: true }).click();
      await expect(page.locator('[name=process]')).toHaveValue(processId);
      for (const [name, value] of Object.entries({ code: 'REF-QUEUE', name: 'Pending reviews', description: 'Pending reviews in the period register', calculation_method: 'Count unresolved reviews in the register', target_value: '0', warning_value: '1', weight: '1' })) {
        await (await control(name)).fill(value);
      }
      await (await control('management_level')).selectOption('OPERATIONAL');
      await (await control('nature')).selectOption('OUTPUT');
      await (await control('unit')).selectOption(data.unit);
      await (await control('owner')).selectOption(data.owner);
      await (await control('unit_of_measure')).selectOption({ index: 1 });
      await (await control('direction')).selectOption('AT_MOST');
      await (await control('periodicity')).selectOption('MONTHLY');
      await page.locator('.form-actions-sticky button[type=submit]').click();
      await expect(page.getByRole('heading', { name: 'Pending reviews', exact: true })).toBeVisible();
    } else {
      await go(data.process);
      await expect(page.locator('#monitoring').getByText('Pending reviews', { exact: false })).toBeVisible();
      await expect(page.locator('#monitoring').getByText('Latest approved value', { exact: true })).toBeVisible();
      await check('managed-monitoring');
      await page.getByRole('link', { name: 'Improve from this measurement', exact: true }).click();
      await expect(page.locator('[name=indicator]')).toBeDisabled();
      await page.locator('.form-actions-sticky button[type=submit]').click();
      await expect(page.getByRole('heading', { name: 'Originating measurement', exact: true })).toBeVisible();
      await check('improvement-origin');
    }
    expect(errors).toEqual([]);
  } catch (error) {
    console.error(page.url(), await page.locator('main').innerText());
    await page.screenshot({path: `${data.artifacts}/failure.png`, fullPage: true});
    throw error;
  } finally { await context.close(); await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
