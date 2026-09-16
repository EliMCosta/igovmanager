// End-to-end pagination checks against the isolated synthetic performance stack.
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

(async () => {
  const directory = path.resolve(__dirname, '../../artifacts/tests/performance');
  const account = JSON.parse(fs.readFileSync(path.join(directory, 'sessions.json')))[1];
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ locale: 'en-US' });
  await context.addCookies(Object.entries(account.cookies).map(([name, value]) => ({ name, value, url: 'http://127.0.0.1:18084' })));
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const url = tab => `http://127.0.0.1:18084/manage/portfolio/projects/${account.project}/views/${tab}/`;
  const visit = async tab => {
    const response = await page.goto(url(tab));
    assert.equal(response.status(), 200);
  };
  try {
    console.log('Checking list pages');
    await visit('work');
    const initial = await page.locator('[data-hierarchy-row]').evaluateAll(rows => rows.map(row => row.dataset.hierarchyRow));
    assert.equal(initial.length, 30);
    const total = await page.locator('.workspace-progress').textContent();
    await page.getByRole('link', { name: 'Next', exact: true }).click();
    const second = await page.locator('[data-hierarchy-row]').evaluateAll(rows => rows.map(row => row.dataset.hierarchyRow));
    assert.equal(second.length, 30);
    assert(second.every(id => !initial.includes(id)));
    assert.equal(await page.locator('.workspace-progress').textContent(), total);
    await page.screenshot({ path: path.join(directory, 'pagination-list.png') });

    console.log('Checking Kanban batches');
    await visit('kanban');
    const column = page.locator('.project-column[data-status="TODO"]');
    assert.equal(await column.locator('[data-task]').count(), 30);
    const count = await column.locator('.project-column-count').textContent();
    assert(Number(count) > 60);
    const nextTask = await column.getAttribute('data-next-task');
    await column.locator('[data-board-more]').click();
    await page.waitForFunction(() => document.querySelectorAll('.project-column[data-status="TODO"] [data-task]').length === 60);
    assert.equal(await column.locator('[data-task]').nth(30).getAttribute('data-task'), nextTask);
    assert.equal(await column.locator('.project-column-count').textContent(), count);
    const ids = await column.locator('[data-task]').evaluateAll(cards => cards.map(card => card.dataset.task));
    assert.equal(new Set(ids).size, 60);
    assert(await column.locator('[data-task]').last().evaluate(card => card.draggable));
    await page.route('**/views/kanban/?*', route => route.abort(), { times: 1 });
    await column.locator('[data-board-more]').click();
    await page.locator('[data-board-announcement].is-error').waitFor();
    assert.equal(await column.locator('[data-task]').count(), 60);
    await column.locator('[data-board-more]').click();
    await page.waitForFunction(() => document.querySelectorAll('.project-column[data-status="TODO"] [data-task]').length === 90);
    await page.screenshot({ path: path.join(directory, 'pagination-kanban.png') });

    console.log('Checking Gantt row windows');
    await visit('gantt');
    const fullGraph = await page.locator('#project-gantt-editor-data').textContent();
    const displayed = JSON.parse(await page.locator('#project-gantt-data').textContent()).length;
    assert(displayed > 100);
    assert.equal(await page.locator('#project-gantt .bar-wrapper').count(), 100);
    await page.getByRole('button', { name: 'Next rows', exact: true }).click();
    assert.equal(await page.locator('#project-gantt .bar-wrapper').count(), displayed - 100);
    await page.locator('[data-gantt-edit]').click();
    assert.equal(await page.locator('#project-gantt .bar-wrapper').count(), 100);
    await page.locator('[data-hierarchy-all="collapse"]').click();
    assert((await page.locator('#project-gantt .bar-wrapper').count()) < 100);
    await page.locator('[data-hierarchy-all="expand"]').click();
    assert.equal(await page.locator('#project-gantt .bar-wrapper').count(), 100);
    await page.locator('[data-gantt-row]').last().click();
    await page.locator('#project-gantt').focus();
    await page.keyboard.press('ArrowDown');
    assert.equal(await page.locator('#project-gantt .bar-wrapper').count(), displayed - 100);
    assert.equal(await page.locator('#project-gantt-editor-data').textContent(), fullGraph);
    assert.equal(await page.locator('.project-timeline').getAttribute('data-gantt-pending'), 'false');
    await page.screenshot({ path: path.join(directory, 'pagination-gantt.png') });
    const noJS = await browser.newContext({ locale: 'en-US', javaScriptEnabled: false });
    await noJS.addCookies(await context.cookies());
    const fallback = await noJS.newPage();
    await fallback.goto(url('kanban') + '?page_TODO=2');
    assert.equal(await fallback.locator('.project-column[data-status="TODO"] [data-task]').count(), 30);
    await fallback.getByRole('link', { name: 'Previous tasks · To do', exact: true }).click();
    assert.equal(await fallback.locator('.project-column[data-status="TODO"] [data-task]').count(), 30);
    await noJS.close();
    assert.deepEqual(errors, []);
    console.log('Pagination: list pages, Kanban loading/retry, Gantt rows/keyboard/full graph passed');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
