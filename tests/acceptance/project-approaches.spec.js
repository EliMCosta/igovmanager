const fs = require('node:fs');
const { test, expect } = require('@playwright/test');
const { endsWith, expectPage, submitAndWait, submitProjectCard } = require('./helpers');

// Each browser gets its own disposable projects because Settings and tasks are mutated.
test('approach defaults, optional views and lightweight Agile execution', async ({ browser, browserName }, testInfo) => {
  test.setTimeout(180000);
  test.skip(!process.env.APPROACH_FIXTURE, 'Requires disposable project-approaches.seed.py fixtures');
  const fixture = JSON.parse(fs.readFileSync(process.env.APPROACH_FIXTURE, 'utf8'));
  const projects = fixture[browserName];
  const context = await browser.newContext({ baseURL: process.env.ACCEPTANCE_BASE_URL, locale: 'en-US', hasTouch: true, viewport: { width: 1440, height: 1000 } });
  await context.addCookies([{ name: 'sessionid', value: fixture.session, url: process.env.ACCEPTANCE_BASE_URL }]);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    for (const [approach, view, hidden] of [['TRADITIONAL', 'gantt', 'Kanban'], ['SCRUM', 'kanban', 'Gantt']]) {
      await page.goto(`/manage/portfolio/projects/${projects[approach]}/`);
      await page.getByRole('link', { name: approach === 'SCRUM' ? 'Task board' : 'Scope and tasks', exact: true }).click();
      await expect(page).toHaveURL(new RegExp(`/views/${view}/`));
      await expect(page.getByRole('navigation', { name: 'Project views' }).getByRole('link', { name: hidden, exact: true })).toHaveCount(0);
      await expect(page.getByRole('navigation', { name: 'Project views' }).getByRole('link', { name: 'List', exact: true })).toBeVisible();
    }
    const base = `/manage/portfolio/projects/${projects.SCRUM}`;
    await page.locator('[data-task-create]').click();
    await expect(page.locator('input[name=title]')).toBeVisible();
    await expect(page.locator('details.form-section')).toHaveCount(4);
    await expect(page.locator('details.form-section[open]')).toHaveCount(0);
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy();
      await page.screenshot({ path: testInfo.outputPath(`agile-create-${width}.png`), fullPage: true });
    }
    await page.locator('input[name=title]').fill('Unscheduled team task');
    await page.getByRole('button', { name: 'Save', exact: true }).focus();
    await Promise.all([page.waitForNavigation({ waitUntil: 'domcontentloaded' }), page.keyboard.press('Enter')]);
    await expectPage(page, /^\/manage\/tasks\/[^/]+\/$/);
    await expect(page.locator('.detail-header-meta')).toContainText('Unassigned');
    const taskId = new URL(page.url()).pathname.split('/').filter(Boolean).at(-1);
    let data = await (await page.request.get(`/api/v1/tasks/${taskId}/`)).json();
    expect(data.parent).toBeNull(); expect(data.start_date).toBeNull(); expect(data.due_date).toBeNull();
    await submitAndWait(page, page.locator(`form${endsWith('action', '/claim/')} button[type=submit]`));
    await expect(page.locator('.detail-header-meta')).not.toContainText('Unassigned');
    await page.goto(`${base}/views/kanban/`);
    const card = page.locator(`[data-task="${taskId}"]`);
    const moveForm = card.locator('form.project-card-form');
    await card.locator('.project-card-actions summary').click();
    await card.locator('select[name=target_status]').selectOption('IN_PROGRESS');
    await card.locator('[data-action-submit]').focus();
    await submitProjectCard(moveForm, () => page.keyboard.press('Enter'));
    await expect(page.locator(`.project-column[data-status=IN_PROGRESS] [data-task="${taskId}"]`)).toBeVisible({ timeout: 30000 });
    await page.locator(`[data-task="${taskId}"] .project-card-actions summary`).click();
    await page.locator(`[data-task="${taskId}"] select[name=target_status]`).selectOption('DONE');
    await submitProjectCard(moveForm, () => card.locator('[data-action-submit]').click());
    await expect(page.locator(`.project-column[data-status=DONE] [data-task="${taskId}"]`)).toBeVisible({ timeout: 30000 });
    data = await (await page.request.get(`/api/v1/tasks/${taskId}/`)).json();
    expect(data.start_date).toBeNull(); expect(data.due_date).toBeNull(); expect(data.status).toBe('DONE');

    await page.getByRole('link', { name: 'Settings', exact: true }).click();
    await expect(page.locator('[name=gantt_enabled]')).not.toBeChecked();
    await expect(page.locator('[name=kanban_enabled]')).toBeChecked();
    await page.locator('[name=gantt_enabled]').check();
    await submitAndWait(page, page.getByRole('button', { name: 'Save settings', exact: true }));
    await expect(page.locator('[name=gantt_enabled]')).toBeChecked();
    await page.getByRole('link', { name: 'Task board', exact: true }).click();
    await expect(page).toHaveURL(new RegExp('/views/kanban/'));
    for (const theme of ['light', 'dark']) {
      await page.evaluate(theme => localStorage.setItem('govtic-theme', theme), theme);
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        for (const view of ['kanban', 'gantt']) {
          await page.goto(`${base}/views/${view}/`);
          await expect(page.getByRole('navigation', { name: 'Project views' })).toBeVisible();
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy();
          await page.screenshot({ path: testInfo.outputPath(`${view}-${theme}-${width}.png`), fullPage: true });
        }
      }
    }
    await page.goto(`${base}/edit/`);
    await page.locator('[name=gantt_enabled]').uncheck();
    await page.locator('[name=kanban_enabled]').uncheck();
    await submitAndWait(page, page.getByRole('button', { name: 'Save settings', exact: true }));
    await page.getByRole('link', { name: 'Scope and tasks', exact: true }).tap();
    await expect(page).toHaveURL(new RegExp('/views/work/'));
    expect((await page.request.get(`${base}/views/gantt/`)).status()).toBe(404);
    expect((await page.request.get(`${base}/views/kanban/`)).status()).toBe(404);
    await page.goto(`${base}/edit/`);
    await page.locator('select[name=approach]').selectOption('TRADITIONAL');
    await expect(page.locator('[name=gantt_enabled]')).toBeChecked();
    await expect(page.locator('[name=kanban_enabled]')).not.toBeChecked();
    await expect(page.locator('[name=default_scheduling_mode]')).toHaveValue('AUTO');
    await page.locator('select[name=manager_role]').selectOption('PROJECT_MANAGER');
    await submitAndWait(page, page.getByRole('button', { name: 'Save settings', exact: true }));
    await expect(page.locator('[data-error-summary]')).toContainText('Before switching to Traditional');
    expect((await (await page.request.get(`/api/v1/portfolio/projects/${projects.SCRUM}/`)).json()).approach).toBe('SCRUM');
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.locator('[name=approach]').scrollIntoViewIfNeeded();
    await expect(page.locator('[name=approach]')).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('settings-error-enlarged-text.png'), fullPage: false });
    expect(errors).toEqual([]);
  } finally { await context.close(); }
});
