const { test, expect } = require('@playwright/test');

async function setup(page, user = '1', project = '1') {
  await page.route('http://columns.test/**', route => route.fulfill({ contentType: 'text/html', body: '<html lang="en"><body></body></html>' }));
  await page.goto('http://columns.test/');
  await page.evaluate(({ user, project }) => {
    window.gettext = value => value;
    window.govticLocale = { language: 'en-US' };
    document.body.innerHTML = `<section class="project-timeline" data-gantt-columns-user="${user}" data-gantt-columns-project="${project}"><div class="project-timeline-controls"></div><div class="project-gantt-layout"><div data-gantt-list class="project-gantt-list"><div class="project-gantt-list-heading"></div><div data-gantt-row="one" class="project-gantt-row"><button type="button" class="project-hierarchy-toggle" data-hierarchy-toggle="one" aria-expanded="true" hidden>−</button><span class="project-hierarchy-spacer" aria-hidden="true"></span><span class="project-gantt-row-copy"><span class="project-gantt-row-title">Task</span><small><span class="project-structure-label">Task</span> · Alice</small></span><button class="project-gantt-locate" aria-label="Locate Task">20% →</button></div></div><div>Timeline</div></div></section><script type="application/json" id="project-gantt-data">${JSON.stringify([{id:'one', start:'2026-09-13', end:null, progress:20, assignee_name:'Alice', status_label:'To do'}])}</script>`;
  }, { user, project });
  await page.addStyleTag({path:'static/css/igovmanager.css'});
  await page.addStyleTag({path:'static/css/project-workspace.css'});
  await page.addScriptTag({path:'static/js/gantt-columns.js'});
}

test('columns persist, reset, isolate users/projects, and retain locate action', async ({page}) => {
  await setup(page);
  await page.getByText('Columns', {exact:true}).click();
  for (const id of ['start','end','assignee','status','type']) await page.locator(`[data-gantt-column="${id}"]`).check();
  await page.locator('[data-gantt-column="progress"]').uncheck();
  const row = page.locator('[data-gantt-row]');
  await expect(row.locator('[data-gantt-column-cell="start"]')).toHaveText('Sep 13, 2026');
  await expect(row.locator('[data-gantt-column-cell="end"]')).toHaveText('—');
  await expect(row.locator('small')).toHaveText('');
  await expect(page.getByRole('button', {name:'Locate Task'})).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.locator('summary')).toBeFocused();
  await setup(page);
  await expect(row.locator('[data-gantt-column-cell]')).toHaveCount(5);
  await setup(page, '2');
  await expect(row.locator('[data-gantt-column-cell]')).toHaveCount(1);
  await setup(page, '1', '2');
  await expect(row.locator('[data-gantt-column-cell]')).toHaveCount(1);
  await setup(page);
  await page.locator('summary').click();
  await page.getByRole('button', {name:'Reset columns'}).click();
  await expect(row.locator('[data-gantt-column-cell]')).toHaveCount(1);
  await expect(row.locator('small')).toHaveText('Task · Alice');
});

test('invalid storage and blocked storage retain usable defaults', async ({page}) => {
  await setup(page);
  await page.evaluate(() => localStorage.setItem('gantt-columns:v1:1:1', '["unknown"]'));
  await setup(page);
  await expect(page.locator('[data-gantt-row] [data-gantt-column-cell]')).toHaveCount(1);
  await page.addInitScript(() => { Object.defineProperty(window, 'localStorage', {get() {throw new Error('blocked');}}); });
  await setup(page);
  await page.locator('summary').click();
  await page.locator('[data-gantt-column="start"]').check();
  await expect(page.locator('[data-gantt-row] [data-gantt-column-cell]')).toHaveCount(2);
});

for (const width of [390, 1280]) test(`column tracks align at ${width}px and survive draft render`, async ({page}) => {
  await page.setViewportSize({width, height:800});
  await setup(page);
  await page.locator('summary').click();
  await page.locator('[data-gantt-column="start"]').check();
  await page.locator('[data-gantt-column="type"]').check();
  await page.keyboard.press('Escape');
  const cells = page.locator('[data-gantt-column-cell="start"]');
  const row = page.locator('[data-gantt-row]');
  const locate = row.locator('.project-gantt-locate');
  const copy = row.locator('.project-gantt-row-copy');
  const beforeHover = await copy.boundingBox();
  await row.hover({ position: { x: 8, y: 24 } });
  await expect(locate).toHaveCSS('opacity', '1');
  expect(await copy.boundingBox()).toEqual(beforeHover);
  await page.mouse.move(0, 790);
  await page.locator('summary').focus();
  // Firefox also includes the scrollable list in the tab order.
  for (let step = 0; step < 3 && !(await locate.evaluate(button => button === document.activeElement)); step++) {
    await page.keyboard.press('Tab');
  }
  await expect(locate).toBeFocused();
  await expect(locate).toHaveCSS('opacity', '1');
  await expect(locate).toBeInViewport({ ratio: 1 });
  const copyBox = await copy.boundingBox();
  const actionBox = await locate.boundingBox();
  const nameBox = await row.locator('.gantt-columns-name').boundingBox();
  expect(actionBox.x).toBeGreaterThanOrEqual(copyBox.x + copyBox.width);
  expect(actionBox.x + actionBox.width).toBeLessThanOrEqual(nameBox.x + nameBox.width);
  expect(Math.abs(actionBox.y + actionBox.height / 2 - nameBox.y - nameBox.height / 2)).toBeLessThan(1);
  for (const group of [false, true]) {
    await row.locator('[data-hierarchy-toggle]').evaluate((toggle, visible) => { toggle.hidden = !visible; }, group);
    for (const id of ['start', 'type', 'progress']) {
      const column = page.locator(`[data-gantt-column-cell="${id}"]`);
      const headerBox = await column.nth(0).boundingBox();
      const cellBox = await column.nth(1).boundingBox();
      expect(Math.abs(headerBox.x - cellBox.x)).toBeLessThan(1);
      expect(Math.abs(headerBox.width - cellBox.width)).toBeLessThan(1);
    }
    const rowBox = await row.boundingBox();
    const locateBox = await row.locator('.project-gantt-locate').boundingBox();
    expect(locateBox.y).toBeGreaterThanOrEqual(rowBox.y);
    expect(locateBox.y + locateBox.height).toBeLessThanOrEqual(rowBox.y + rowBox.height);
    await expect(row.locator('.project-hierarchy-spacer')).toHaveCSS('display', group ? 'none' : 'block');
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.evaluate(() => document.querySelector('.project-timeline').ganttColumns.render(document.querySelector('[data-gantt-list]'), [{id:'one', start:'2026-09-15', progress:20, structure_label:'Task'}]));
  await expect(cells.nth(1)).toHaveText('Sep 15, 2026');
  await page.screenshot({path:test.info().outputPath(`gantt-columns-${width}.png`)});
});

test('list splitter resizes by drag and keyboard, persists, and survives draft render', async ({page}) => {
  await page.setViewportSize({width: 1280, height: 800});
  await setup(page);
  const list = page.locator('[data-gantt-list]'), splitter = page.getByRole('separator', {name: 'Resize schedule item list'});
  const width = async () => (await list.boundingBox()).width;
  const initial = await width(), handle = await splitter.boundingBox();
  await page.mouse.move(handle.x, handle.y + 20); await page.mouse.down();
  await page.mouse.move(handle.x + 100, handle.y + 20, {steps: 4}); await page.mouse.up();
  // Pointer coordinates and the saved CSS width are rounded to whole pixels.
  const dragged = await width();
  expect(Math.abs(dragged - (initial + 100))).toBeLessThanOrEqual(1);
  await splitter.focus(); await page.keyboard.press('ArrowLeft');
  const resized = await width();
  expect(resized).toBe(dragged - 16);
  await page.evaluate(() => document.querySelector('.project-timeline').ganttColumns.render(document.querySelector('[data-gantt-list]'), JSON.parse(document.getElementById('project-gantt-data').textContent)));
  await expect(page.locator('.project-gantt-layout > .gantt-list-resizer')).toHaveCount(1);
  await setup(page);
  expect(await width()).toBe(resized);
  const reset = await splitter.boundingBox(); await page.mouse.dblclick(reset.x, reset.y + 20);
  expect(await width()).toBe(initial);
});
