const fs = require('node:fs');
const { test, expect } = require('@playwright/test');

test('schedule preview, cancel, keyboard apply and warnings across views', async ({ browser }, testInfo) => {
  test.setTimeout(150000);
  test.skip(!process.env.SCHEDULING_FIXTURE, 'Requires disposable scheduling.seed.py fixture');
  const fixture = JSON.parse(fs.readFileSync(process.env.SCHEDULING_FIXTURE, 'utf8'));
  const context = await browser.newContext({baseURL:process.env.ACCEPTANCE_BASE_URL, locale:'en-US', viewport:{width:1440,height:1000}});
  await context.addCookies([{name:'sessionid',value:fixture.session,url:process.env.ACCEPTANCE_BASE_URL}]);
  const page = await context.newPage();
  const errors=[]; page.on('pageerror',e=>errors.push(e.message));
  const base = `/management/projects/${fixture.project}`;
  try {
    await page.goto(`/management/tasks/${fixture.second}/edit/`);
    await expect(page.locator('select[name=scheduling_mode]')).toHaveValue('AUTO');
    const dependencyUrl = `${base}/dependencies/create/`;
    await page.goto(dependencyUrl);
    await page.locator('select[name=predecessor]').selectOption(fixture.first);
    await page.locator('select[name=successor]').selectOption(fixture.second);
    await page.locator('input[name=lag]').fill('10');
    await page.locator('button[type=submit]').last().click();
    await expect(page.locator('[data-schedule-preview]')).toBeVisible();
    await expect(page.locator('[data-schedule-preview]')).toContainText('Scheduling successor');
    await expect(page.locator('[data-schedule-preview]')).toContainText(/deadline|prazo/i);
    await page.setViewportSize({width:390,height:1000});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1)).toBeTruthy();
    await page.screenshot({path:testInfo.outputPath("preview-mobile.png"),fullPage:true});
    await page.setViewportSize({width:1440,height:1000});
    const before = await (await page.request.get(`/api/v1/tasks/${fixture.second}/`)).json();
    const token = await page.locator('input[name=preview_token]').inputValue();
    await page.getByRole('link', {name:/Cancel|Cancelar/,exact:true}).last().click();
    expect((await (await page.request.get(`/api/v1/tasks/${fixture.second}/`)).json()).start_date).toBe(before.start_date);
    await page.goto(dependencyUrl);
    await page.locator('select[name=predecessor]').selectOption(fixture.first);
    await page.locator('select[name=successor]').selectOption(fixture.second);
    await page.locator('input[name=lag]').fill('10');
    await page.locator('button[type=submit]').last().click();
    await expect(page.locator('[data-schedule-preview]')).toBeVisible();
    await page.getByRole('button', {name:'Apply reviewed changes',exact:true}).focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/projects/${fixture.project}/views/gantt/`), {timeout:20000});
    await expect(page.locator('.project-gantt-row-copy').filter({hasText:'Scheduling successor'})).toContainText('Schedule warning');
    await page.goto(`${base}/views/kanban/`);
    await expect(page.locator(`[data-task="${fixture.second}"]`)).toContainText('task deadline');
    const after = await (await page.request.get(`/api/v1/tasks/${fixture.second}/`)).json();
    expect(after.start_date > before.start_date).toBeTruthy();
    expect(after.schedule_warnings.length).toBeGreaterThan(0);
    await page.goto(`/management/tasks/${fixture.second}/`);
    await expect(page.locator('.ui-alert-warning')).toContainText([/deadline|prazo/i,/target|meta/i]);
    await page.screenshot({path:testInfo.outputPath('task-schedule.png'),fullPage:true});
    for (const width of [1440,768,390]) {
      await page.setViewportSize({width,height:1000});
      await page.goto(`${base}/`);
      await expect(page.getByText(/Forecast finish/)).toBeVisible();
      expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1)).toBeTruthy();
      await page.screenshot({path:testInfo.outputPath(`project-${width}.png`),fullPage:true});
    }
    expect(token).toBeTruthy();
    expect(errors).toEqual([]);
  } finally { await context.close(); }
});
