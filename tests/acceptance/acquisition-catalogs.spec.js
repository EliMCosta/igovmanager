const fs = require('node:fs');
const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { acquisitionScenario } = require('./acquisition-catalogs.browser.cjs');

test('catalog import, historical compatibility and responsive acquisition UI', async ({ page }, testInfo) => {
  test.skip(!process.env.ACQUISITION_FIXTURE, 'Requires acquisition-catalogs.seed.py and a running worker in an isolated database.');
  test.setTimeout(180000);
  const fixture = JSON.parse(fs.readFileSync(process.env.ACQUISITION_FIXTURE, 'utf8'));
  await page.context().addCookies([{name:'sessionid',value:fixture.session,url:process.env.ACCEPTANCE_BASE_URL}]);
  const errors=[];
  page.on('pageerror', error => errors.push(error.message));
  await page.emulateMedia({reducedMotion:'reduce'});
  const result = await acquisitionScenario(page, {contractId: fixture.contract});
  for (const width of [1440,768,390]) {
    await page.setViewportSize({width,height:1000});
    for (const theme of ['light','dark']) {
      await page.evaluate(value => {document.documentElement.dataset.theme=value;},theme);
      const accessibility = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
      expect(accessibility.violations).toEqual([]);
      await page.screenshot({path:testInfo.outputPath(`acquisitions-${width}-${theme}.png`),fullPage:true});
    }
    if (width===768) {
      await page.evaluate(() => {document.documentElement.style.fontSize='200%';});
      expect(await page.evaluate(() => document.documentElement.scrollWidth<=innerWidth+1)).toBeTruthy();
      await page.evaluate(() => {document.documentElement.style.fontSize='';});
    }
  }
  await page.goto(result.versionUrl);
  await expect(page.getByText('Import mapping used',{exact:true})).toBeVisible();
  expect(errors).toEqual([]);
});
