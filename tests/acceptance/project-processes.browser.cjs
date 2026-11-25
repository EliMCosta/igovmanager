// A process run inside a project, in steps the test runs the engine's jobs between:
// start (the project's Processes tab, starting a process with its reference and executor),
// board (the executor's Kanban refuses finishing a step that asks for evidence, with the reason; the Gantt marks
// the process steps).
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
  try {
    if (data.step === 'start') {
      await go(data.processes);
      await expect(page.getByRole('link', { name: 'Processes', exact: true })).toHaveAttribute('aria-current', 'page');
      await page.getByRole('link', { name: 'Start process' }).click();
      await page.getByLabel('Reference').fill('Product X');
      await page.getByLabel('Executor').selectOption(data.executor);
      await page.getByRole('button', { name: 'Start process' }).click();
      await expect(page.getByText('Process started. Its tasks appear in the project shortly.')).toBeVisible();
      await expect(page.locator('main')).toContainText('Product X');
      await expect(page.locator('details.workflow-action[data-destructive] > summary')).toHaveClass(/ui-button-destructive/);
      await check();
      await page.screenshot({ path: `${data.artifacts}/project-processes.png`, fullPage: true });
    } else {
      await go(data.kanban);
      const card = page.locator(`[data-task="${data.task}"]`);
      await expect(card).toContainText('Process step');
      await page.setViewportSize({ width: 2100, height: 1200 });  // the card and the Done column in one view
      // The step waits for its evidence, which only Done on its page sends: the board says why and keeps the card.
      await card.locator('.project-card-meta').dragTo(page.locator('[data-status="DONE"] .project-column-cards'), { targetPosition: { x: 24, y: 24 } });
      const status = page.locator('[data-board-announcement]');
      await expect(status).toHaveText('Attach the evidence before completing this step.');
      await expect(status).toHaveClass(/is-error/);
      await expect(page.locator(`[data-status="TODO"] [data-task="${data.task}"]`)).toBeVisible();
      await page.screenshot({ path: `${data.artifacts}/project-processes-kanban.png`, fullPage: true });
      await go(data.gantt);
      await expect(page.getByText('⚙ Process step · Prepare · Product Y').first()).toBeVisible();
      await page.screenshot({ path: `${data.artifacts}/project-processes-gantt.png`, fullPage: true });
    }
    expect(errors).toEqual([]);
    console.log(`Project processes step ${data.step} passed.`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
