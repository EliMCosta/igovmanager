const fs = require('node:fs');
const {test, expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

test('service governance preserves approval and verifies effectiveness', async ({page}) => {
  test.skip(!process.env.SERVICE_MANAGEMENT_FIXTURE, 'Requires an isolated service pilot');
  test.setTimeout(120000);
  const fixture = JSON.parse(fs.readFileSync(process.env.SERVICE_MANAGEMENT_FIXTURE, 'utf8'));
  await page.context().addCookies([{name:'sessionid', value:fixture.session, url:process.env.ACCEPTANCE_BASE_URL}]);
  // Use the app's supported English locale so validation is independent of the workstation language.
  await page.context().addCookies([{name:'django_language', value:'en', url:process.env.ACCEPTANCE_BASE_URL}]);
  const errors=[];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(`/manage/management/service-management/policies/${fixture.policy}/`);
  await expect(page.getByRole('heading', {name:'Routine maintenance', exact:true})).toBeVisible();
  await expect(page.getByRole('link', {name:'Edit', exact:true})).toHaveCount(0);
  await expect(page.getByRole('button', {name:'Revoke policy'})).toBeVisible();
  for (const width of [1280,768,390]) {
    await page.setViewportSize({width,height:900});
    await page.goto('/manage/management/service-management/');
    await expect(page.locator('main')).toContainText('Service outcomes');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    const accessibility = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
    expect(accessibility.violations).toEqual([]);
    await page.screenshot({path:test.info().outputPath(`service-governance-${width}.png`), fullPage:true});
  }
  await page.goto(`/manage/management/service-management/improvements/${fixture.improvement}/`);
  await page.getByLabel('Reason and evidence').fill('The measured response remains above the target.');
  await page.getByLabel('Result', {exact:false}).selectOption('false');
  await page.getByRole('button', {name:'Verify effectiveness'}).focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('alert')).toContainText('Action recorded.');
  await expect(page.getByRole('button', {name:'Verify effectiveness'})).toBeVisible();
  await page.getByLabel('Reason and evidence').fill('A new measurement confirms the agreed response target.');
  await page.getByLabel('Result', {exact:false}).selectOption('true');
  await page.getByRole('button', {name:'Verify effectiveness'}).click();
  await expect(page.getByRole('alert')).toContainText('Action recorded.');
  await expect(page.getByRole('button', {name:'Verify effectiveness'})).toHaveCount(0);
  await expect(page.getByRole('link', {name:'Edit', exact:true})).toHaveCount(0);
  expect(errors).toEqual([]);
});
