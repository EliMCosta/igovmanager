const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const evidence = [];
  for (const [name, engine] of Object.entries({chromium, firefox, webkit})) {
    const endpoint = process.env[`PLAYWRIGHT_${name.toUpperCase()}_WS_ENDPOINT`];
    const browser = endpoint ? await engine.connect(endpoint) : await engine.launch();
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}, locale: 'en-US'});
    await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
      expect((await page.goto(new URL(data.path, data.base).href)).status()).toBe(200);
      const original = page.url();
      const toolbar = page.locator('form.task-toolbar');
      await toolbar.locator('.filter-toggle').click();
      const priority = page.locator('#task-priority_search');
      await priority.fill('High');
      await page.locator('#task-priority_popup [data-value="HIGH"]').click();
      await expect(page.locator('#task-priority_popup')).toBeVisible();
      await priority.fill('Urgent');
      await page.locator('#task-priority_popup [data-value="URGENT"]').click();
      expect(page.url()).toBe(original);
      expect(await page.locator('#task-priority').evaluate(select => [...select.selectedOptions].map(option => option.value))).toEqual(['HIGH', 'URGENT']);
      const openReport = await new AxeBuilder({page}).include('form.task-toolbar').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
      expect(openReport.violations.map(v => ({id: v.id, targets: v.nodes.map(n => n.target)}))).toEqual([]);
      await expect(page.locator('#task-priority_popup .tomselect-checkbox:not([aria-hidden="true"])')).toHaveCount(0);
      await priority.press('Escape');
      if (!await page.locator('#task-due_search').isVisible()) await toolbar.locator('.filter-toggle').click();
      await page.locator('#task-due_search').fill('Overdue');
      await page.locator('#task-due_popup [data-value="overdue"]').click();
      await page.locator('#task-due_search').press('Escape');
      await toolbar.getByRole('button', {name: 'Apply filters', exact: true}).click();
      await page.waitForURL(url => url.searchParams.has('priority'));
      expect(new URL(page.url()).searchParams.getAll('priority').filter(Boolean)).toEqual(['HIGH', 'URGENT']);
      await expect(page.getByRole('link', {name: 'High overdue', exact: true})).toBeVisible();
      await expect(page.getByRole('link', {name: 'Urgent overdue', exact: true})).toBeVisible();
      await expect(page.getByRole('link', {name: 'Normal overdue', exact: true})).toHaveCount(0);
      await expect(page.getByRole('link', {name: 'Urgent future', exact: true})).toHaveCount(0);
      await page.locator('th a[href*="sort=priority"]').click();
      expect(new URL(page.url()).searchParams.getAll('priority').filter(Boolean)).toEqual(['HIGH', 'URGENT']);
      await page.getByRole('link', {name: 'Kanban', exact: true}).click();
      expect(new URL(page.url()).searchParams.getAll('priority').filter(Boolean)).toEqual(['HIGH', 'URGENT']);
      await expect(page.locator('.task-board-view')).toBeVisible();
      await page.getByRole('link', {name: 'List', exact: true}).click();
      await page.reload();
      await expect(page.locator('[data-filter-param="priority"]')).toHaveCount(2);
      const chips = toolbar.locator(':scope > .filter-options + .filter-chips');
      await expect(chips.locator('[data-filter-param="priority"]')).toHaveCount(2);
      for (const width of [320, 768, 1440]) {
        await page.setViewportSize({width, height: 1000});
        if (width === 1440) {
          const toggleBox = await toolbar.locator('.filter-toggle').boundingBox();
          const chipsBox = await chips.boundingBox();
          expect(Math.abs(chipsBox.y + chipsBox.height / 2 - toggleBox.y - toggleBox.height / 2)).toBeLessThan(1);
          expect(chipsBox.x).toBeGreaterThanOrEqual(toggleBox.x + toggleBox.width);
        }
        await toolbar.locator('.filter-toggle').click();
        const report = await new AxeBuilder({page}).include('form.task-toolbar').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
        expect(report.violations.map(v => ({id: v.id, nodes: v.nodes.map(n => n.target)}))).toEqual([]);
        await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
        await page.screenshot({path: `${data.artifacts}/${name}-${width}.png`, fullPage: true});
        await toolbar.locator('.filter-toggle').click();
      }
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await toolbar.locator('.filter-toggle').click();
      await expect(priority).toBeVisible();
      await priority.focus();
      await priority.press('ArrowDown');
      await priority.press('Escape');
      await page.screenshot({path: `${data.artifacts}/${name}-text-200.png`, fullPage: true});
      await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
      if (await toolbar.locator('details').evaluate(details => details.open)) await toolbar.locator('.filter-toggle').click();
      await page.getByRole('link', {name: 'Remove: Priority: High', exact: true}).click();
      await expect(page.getByRole('link', {name: 'High overdue', exact: true})).toHaveCount(0);
      await expect(page.getByRole('link', {name: 'Urgent overdue', exact: true})).toBeVisible();
      expect(new URL(page.url()).searchParams.getAll('priority').filter(Boolean)).toEqual(['URGENT']);
      await page.goBack();
      await expect(page.getByRole('link', {name: 'High overdue', exact: true})).toBeVisible();
      await toolbar.locator('.filter-toggle').click();
      await page.getByRole('link', {name: 'Clear filters', exact: true}).click();
      await expect(page.getByRole('link', {name: 'Normal overdue', exact: true})).toBeVisible();
      await expect(page.getByRole('link', {name: 'Urgent future', exact: true})).toBeVisible();
      expect(errors).toEqual([]);
      if (name === 'chromium') {
        const native = await browser.newContext({javaScriptEnabled: false});
        await native.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
        const fallback = await native.newPage();
        await fallback.goto(new URL(data.path, data.base).href);
        await fallback.locator('.task-toolbar .filter-toggle').click();
        await fallback.locator('#task-priority').selectOption(['HIGH', 'URGENT']);
        await fallback.locator('.task-toolbar').getByRole('button', {name: 'Apply filters', exact: true}).click();
        expect(new URL(fallback.url()).searchParams.getAll('priority').filter(Boolean)).toEqual(['HIGH', 'URGENT']);
        await expect(fallback.getByRole('link', {name: 'Normal overdue', exact: true})).toHaveCount(0);
        await native.close();
        const touch = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
        await touch.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
        const mobile = await touch.newPage();
        await mobile.goto(new URL(data.path, data.base).href);
        await mobile.locator('.task-toolbar .filter-toggle').tap();
        await mobile.locator('#task-priority_search').tap();
        await mobile.locator('#task-priority_popup [data-value="HIGH"]').tap();
        await mobile.locator('#task-priority_popup [data-value="URGENT"]').tap();
        await mobile.locator('.task-toolbar').getByRole('button', {name: 'Apply filters', exact: true}).tap();
        await expect(mobile.getByRole('link', {name: 'High overdue', exact: true})).toBeVisible();
        await expect(mobile.getByRole('link', {name: 'Urgent overdue', exact: true})).toBeVisible();
        await expect(mobile.getByRole('link', {name: 'Normal overdue', exact: true})).toHaveCount(0);
        await mobile.screenshot({path: `${data.artifacts}/chromium-touch-390.png`, fullPage: true});
        await touch.close();
      }
      evidence.push({engine: name, widths: [320, 768, 1440], textScale: 200, axeViolations: 0, openMenuAxeViolations: 0, touch: name === 'chromium', nativeFallback: name === 'chromium', journey: 'passed'});
    } finally { await browser.close(); }
  }
  fs.writeFileSync(`${data.artifacts}/results.json`, JSON.stringify(evidence, null, 2));
})().catch(error => { console.error(error); process.exitCode = 1; });
