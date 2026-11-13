const { chromium, firefox, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('node:fs');
const path = require('node:path');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await ({ chromium, firefox }[data.engine]).launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: 'en-US' });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [], metrics = [];
  page.on('pageerror', error => errors.push(error.message));
  await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
  await page.route('**/static/**', route => {
    const file = path.resolve('static', new URL(route.request().url()).pathname.slice('/static/'.length));
    if (!file.startsWith(path.resolve('static') + path.sep) || !fs.existsSync(file)) return route.abort();
    const types = { '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' };
    return route.fulfill({ body: fs.readFileSync(file), contentType: types[path.extname(file)] || 'application/octet-stream' });
  });
  const url = `${data.base}/manage/portfolio/projects/${data.project}/views/gantt/`;
  try {
    for (const width of [1440, 1280, 768, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(url);
      await expect(page.locator('#project-gantt svg.gantt')).toBeVisible();
      await page.evaluate(() => document.fonts.ready);
      await expect.poll(() => page.locator('[data-project-viewport]').getAttribute('style')).toContain('--project-viewport-top');
      metrics.push(await page.evaluate(() => ({ width: innerWidth,
        toolbar: document.querySelector('.project-timeline .project-view-toolbar').getBoundingClientRect().height,
        chart: document.querySelector('.project-gantt-layout').getBoundingClientRect().height,
        top: document.querySelector('.project-gantt-layout').getBoundingClientRect().top,
        visibleRows: [...document.querySelectorAll('[data-gantt-row]')].filter(row => {
          const bounds = row.getBoundingClientRect();
          const layout = document.querySelector('.project-gantt-layout').getBoundingClientRect();
          return !row.hidden && bounds.top >= document.querySelector('.project-gantt-list-heading').getBoundingClientRect().bottom && bounds.bottom <= Math.min(innerHeight, layout.bottom);
        }).length,
        overflow: document.documentElement.scrollWidth > innerWidth,
      })));
      await page.screenshot({ path: path.join(data.artifacts, `${data.baseline ? 'before' : 'after'}-${width}.png`), fullPage: true });
      if (data.baseline) continue;
      if (width === 1440) await page.screenshot({ path: path.join(data.artifacts, 'desktop.png') });
      expect(metrics.at(-1).overflow).toBe(false);
      if (width === 1440) {
        expect(metrics.at(-1).toolbar).toBeLessThan(80);
        expect(metrics.at(-1).chart).toBeGreaterThan(440);
        expect(metrics.at(-1).visibleRows).toBeGreaterThanOrEqual(8);
      }
      const projectDetails = page.locator('.project-schedule-context');
      await expect(projectDetails).not.toHaveAttribute('open', '');
      await projectDetails.locator(':scope > summary').focus();
      await page.keyboard.press('Enter');
      await expect(projectDetails.locator('.project-schedule-summary')).toBeVisible();
      await page.keyboard.press('Enter');
      await expect(projectDetails.locator('.project-schedule-summary')).not.toBeVisible();
      await expect(page.locator('[data-gantt-selection]')).toBeEmpty();
      const more = page.locator('[data-gantt-more] .action-menu > button');
      await more.focus(); await page.keyboard.press('ArrowDown');
      await expect(page.locator('[data-gantt-start]')).toBeFocused();
      await page.keyboard.press('Escape'); await expect(more).toBeFocused();
      await expect(page.locator('[data-gantt-start]')).not.toBeVisible();
      await more.click();
      await page.locator('[data-hierarchy-all="collapse"]').click();
      await expect(page.locator('[data-gantt-row]:visible')).toHaveCount(1);
      await more.click();
      await page.locator('[data-hierarchy-all="expand"]').click();
      await expect(page.locator('[data-gantt-row]:visible')).toHaveCount(23);
      await page.locator('[data-gantt-scale]').selectOption('Month');
      await expect(page.getByRole('button', { name: 'Zoom out', exact: true })).toBeInViewport({ ratio: 1 });
      await expect(page.getByRole('button', { name: 'Zoom in', exact: true })).toBeInViewport({ ratio: 1 });
      await page.getByRole('button', { name: 'Zoom in', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Reset zoom', exact: true })).toHaveText('125%');
      await page.getByRole('button', { name: 'Reset zoom', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Reset zoom', exact: true })).toHaveText('100%');
      await page.locator('[data-gantt-today]').click();
      await page.locator('.gantt-columns-menu > summary').click();
      await expect(page.locator('.gantt-columns-options')).toBeInViewport({ ratio: 1 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.locator('[data-gantt-column="start"]').check();
      await page.keyboard.press('Escape');
      await expect(page.locator('[data-gantt-column-cell="start"]')).toHaveCount(24);
      await page.locator('.gantt-columns-menu > summary').click();
      await page.getByRole('button', { name: 'Reset columns', exact: true }).click();
      await page.keyboard.press('Escape');
      const list = page.locator('[data-gantt-list]'), chart = page.locator('#project-gantt .gantt-container');
      await list.evaluate(el => { el.scrollTop = 180; });
      await expect.poll(() => chart.evaluate(el => el.scrollTop)).toBeGreaterThan(100);
      expect(Math.abs(await chart.evaluate(el => el.scrollTop) - await list.evaluate(el => el.scrollTop))).toBeLessThan(2);
      await page.locator('.project-gantt-legend > summary').click();
      await expect(page.locator('.project-gantt-legend-body')).toBeVisible();
      await page.locator('.project-gantt-legend > summary').click();
      await page.locator('[data-project-expand]').click();
      await expect(page.locator('[data-project-viewport]')).toHaveAttribute('data-project-view-mode', 'workspace');
      await page.locator('[data-project-expand]').click();
      await more.click();
      await page.locator('[data-gantt-help]').click();
      await expect(page.getByRole('dialog')).toContainText('Gantt shortcuts');
      await page.keyboard.press('Escape');
    }
    if (!data.baseline) {
      await page.setViewportSize({ width: 1440, height: 1000 }); await page.goto(url);
      await page.locator('[data-gantt-edit]').click();
      await expect(page.locator('[data-gantt-edit-actions]')).toBeVisible();
      await page.locator('[data-gantt-more] .action-menu > button').click();
      await page.locator('[data-hierarchy-all="collapse"]').click();
      await expect(page.locator('[data-gantt-row]:visible')).toHaveCount(1);
      await page.locator('[data-gantt-more] .action-menu > button').click();
      await page.locator('[data-hierarchy-all="expand"]').click();
      await expect(page.locator('[data-gantt-row]:visible')).toHaveCount(23);
      await page.screenshot({ path: path.join(data.artifacts, 'editing.png') });
      await page.goto(url);
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      const enlargedRow = page.locator('[data-gantt-row]').nth(1);
      await expect.poll(() => enlargedRow.evaluate(row => row.getBoundingClientRect().height)).toBe(96);
      const rowFits = async () => enlargedRow.evaluate(row => {
        const copy = row.querySelector('.project-gantt-row-copy');
        const id = row.dataset.ganttRow;
        const bar = document.querySelector(`.bar-wrapper[data-id="${id}"] .bar`);
        const bounds = row.getBoundingClientRect(), shape = bar.getBoundingClientRect();
        return copy.getBoundingClientRect().height <= bounds.height && Math.abs(bounds.y + bounds.height / 2 - shape.y - shape.height / 2) < 2;
      });
      await expect.poll(rowFits).toBe(true);
      await page.locator('[data-gantt-edit]').click();
      await expect.poll(rowFits).toBe(true);
      await page.screenshot({ path: path.join(data.artifacts, 'text-200.png'), fullPage: true });
      await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
      await expect.poll(() => enlargedRow.evaluate(row => row.getBoundingClientRect().height)).toBe(48);
      await expect.poll(rowFits).toBe(true);
      await page.goto(url);
      // Wait for the chart's layout before clicking the toolbar: Firefox may
      // finish navigation before the schedule adjusts its viewport position.
      await expect(page.locator('#project-gantt svg.gantt')).toBeVisible();
      await page.evaluate(() => document.fonts.ready);
      await expect.poll(() => page.locator('[data-project-viewport]').getAttribute('style')).toContain('--project-viewport-top');
      await page.locator('[data-gantt-more] .action-menu > button').click();
      for (const label of ['Simulate rescheduling', 'Add dependency', 'Register baseline', 'Import from MS Project', 'Export to MS Project']) {
        await expect(page.locator('[data-gantt-more]').getByRole('link', { name: label, exact: true })).toBeVisible();
      }
      await page.screenshot({ path: path.join(data.artifacts, 'more-actions.png') });
      const download = page.waitForEvent('download');
      await page.getByRole('link', { name: 'Export to MS Project', exact: true }).click();
      const exported = await download;
      await exported.saveAs(path.join(data.artifacts, 'project.xml'));
      expect(fs.readFileSync(path.join(data.artifacts, 'project.xml'), 'utf8')).toContain('<Project');
      await page.keyboard.press('Escape');
      const axe = await new AxeBuilder({ page }).include('.project-timeline').withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze();
      fs.writeFileSync(path.join(data.artifacts, 'axe.json'), JSON.stringify(axe.violations, null, 2));
      expect(axe.violations).toEqual([]);
      await context.addCookies([{ name: 'sessionid', value: data.reader_session, url: data.base }]);
      await page.goto(url);
      await expect(page.locator('#project-gantt svg.gantt')).toBeVisible();
      await expect(page.locator('[data-gantt-edit]')).toBeDisabled();
      expect(await page.locator('#project-gantt-editor-data').evaluate(el => JSON.parse(el.textContent).can_edit)).toBe(false);
      await expect(page.locator('[data-task-create]')).toHaveCount(0);
      await expect(page.locator('.project-gantt-heading')).toContainText('23 itens no cronograma, incluindo agrupadores');
      await page.locator('[data-gantt-more] .action-menu > button').click();
      await expect(page.locator('[data-gantt-more] a')).toHaveCount(1);
      await page.locator('[data-hierarchy-all="collapse"]').click();
      await expect(page.locator('[data-gantt-row]:visible')).toHaveCount(1);
      await page.screenshot({ path: path.join(data.artifacts, 'reader-pt-br.png') });
    }
    expect(errors).toEqual([]);
  } finally {
    fs.writeFileSync(path.join(data.artifacts, `${data.baseline ? 'before' : 'after'}-metrics.json`), JSON.stringify(metrics, null, 2));
    await page.screenshot({ path: path.join(data.artifacts, 'last-state.png') });
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
