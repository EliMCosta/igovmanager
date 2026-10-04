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
  const check = async name => {
    const report = await new AxeBuilder({ page }).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze();
    expect(report.violations.map(item => ({ id: item.id, targets: item.nodes.map(node => node.target) }))).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: `${data.artifacts}/${name}.png`, fullPage: true });
  };
  try {
    if (data.phase === 'adopt') {
      await go(data.reference);
      await check('catalog-desktop');
      await page.getByLabel('Search workflows', { exact: true }).fill('indicator measurements');
      await page.getByLabel('Search workflows', { exact: true }).press('Enter');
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
      await go(data.template);
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      // Valid start/end step codes coexist with the flow's boundary gateways.
      for (const id of ['fork_start', 'join_end', 'flow_fork', 'flow_join']) {
        await expect(page.locator(`[data-element-id="Gateway_${id}"]`)).toBeVisible();
      }
      await expect(page.getByText('Collect <documents> & "evidence"', { exact: true }).first()).toBeVisible();
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await check(`template-${width}`);
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      for (const [name, extension] of [['Download BPMN', '.bpmn'], ['Export SVG', '.svg']]) {
        const pending = page.waitForEvent('download');
        await page.getByRole('button', { name, exact: true }).click();
        const download = await pending;
        expect(download.suggestedFilename()).toContain(extension);
        const artifact = fs.readFileSync(await download.path(), 'utf8');
        const decoded = await page.evaluate(({ artifact, extension }) => {
          const doc = new DOMParser().parseFromString(artifact, 'application/xml');
          if (extension === '.bpmn') return [...doc.getElementsByTagNameNS('http://www.omg.org/spec/BPMN/20100524/MODEL', 'userTask')].map(node => node.getAttribute('name')).join(' ');
          return doc.documentElement.textContent;
        }, { artifact, extension });
        expect(decoded).toContain('<documents>');
      }
      await page.route('**/vendor/bpm-editor.js', route => route.abort());
      await page.reload();
      await expect(page.getByText('Use both completed inputs.', { exact: true })).toBeVisible();
      await page.unroute('**/vendor/bpm-editor.js');
      await go(referenceUrl);
      await page.route('**/vendor/bpm-editor.js', route => route.abort());
      await page.reload();
      await expect(page.getByRole('heading', { name: 'Activities and tasks', exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Download BPMN', exact: true })).toBeVisible();
      await page.unroute('**/vendor/bpm-editor.js');
      await go(referenceUrl);
      await page.getByRole('link', { name: 'Adopt into my unit', exact: true }).click();
      await page.locator('#id_unit').selectOption(data.unit);
      await page.locator('[name=owner]').selectOption(data.owner);
      await check('adoption');
      await page.getByRole('button', { name: 'Adopt process', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Continuous monitoring', exact: true })).toBeVisible();
      await expect(page.locator('[data-bpm-status]')).toHaveText('Model ready.');
      const processId = new URL(page.url()).pathname.match(/processes\/([^/]+)\/$/)[1];
      await page.locator('#monitoring').getByRole('link', { name: 'Add indicator', exact: true }).click();
      await expect(page.locator('[name=process]')).toHaveValue(processId);
      for (const [name, value] of Object.entries({ code: 'REF-QUEUE', name: 'Pending reviews', description: 'Pending reviews in the period register', calculation_method: 'Count unresolved reviews in the register', target_value: '0', warning_value: '1', weight: '1' })) {
        await page.locator(`[name=${name}]`).fill(value);
      }
      await page.locator('[name=management_level]').selectOption('OPERATIONAL');
      await page.locator('[name=nature]').selectOption('OUTPUT');
      await page.locator('#id_unit').selectOption(data.unit);
      await page.locator('[name=owner]').selectOption(data.owner);
      await page.locator('[name=unit_of_measure]').selectOption({ index: 1 });
      await page.locator('[name=direction]').selectOption('AT_MOST');
      await page.locator('[name=periodicity]').selectOption('MONTHLY');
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
  } finally { await context.close(); await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
