const fs = require('node:fs');
const {test, expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const {hrefTo, openPreferences, submitAndWait} = require('./helpers');

test('catalog items own their version navigation and the global index is read-only', async ({page}, testInfo) => {
  test.skip(!process.env.RELEASE_FIXTURE, 'Requires the release acceptance fixture');
  test.setTimeout(120000);
  const fixture = JSON.parse(fs.readFileSync(process.env.RELEASE_FIXTURE, 'utf8'));
  await page.context().addCookies([{name: 'sessionid', value: fixture.session, url: process.env.ACCEPTANCE_BASE_URL}]);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  for (const item of fixture.catalog_items) {
    const response = await page.goto(item.url);
    expect(response.ok()).toBeTruthy();
    await page.locator('[data-context-tabs]').getByRole('link', {name: 'Release versions', exact: true}).click();
    await expect(page).toHaveURL(new RegExp('tab=versions'));
    await expect(page.locator('[data-context-tabs] [aria-current="page"]')).toHaveText('Release versions');
    await page.getByRole('link', {name: 'New release version', exact: true}).click();
    await expect(page.locator('[name="target"]')).toBeDisabled();
    await expect(page.locator('[name="target"]')).toHaveValue(`${item.field}:${item.pk}`);
    await page.getByRole('link', {name: 'Cancel', exact: true}).click();
    await expect(page).toHaveURL(new RegExp('tab=versions'));
  }
  const product = fixture.catalog_items.find(item => item.field === 'product');
  for (const width of [1280, 768, 390]) {
    await page.setViewportSize({width, height: 900});
    await page.goto(product.url + '?tab=versions');
    await expect(page.getByRole('link', {name: '2.0.0', exact: true})).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    await page.screenshot({path: testInfo.outputPath(`catalog-versions-${width}.png`), fullPage: true});
  }
  // Back to desktop, where the language selector lives in the top bar (phones reach it from the account menu).
  await page.setViewportSize({width: 1280, height: 900});
  await page.getByRole('link', {name: '2.0.0', exact: true}).focus();
  await expect(page.getByRole('link', {name: '2.0.0', exact: true})).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(new RegExp(`/records/versions/${fixture.version}/`));
  await expect(page.locator('[data-context-tabs] [aria-current="page"]')).toHaveText('Release versions');
  await page.locator(`main a${hrefTo(`/manage/management/releases/records/releases/${fixture.release}/`)}`).click();
  await expect(page).toHaveURL(new RegExp(`/records/releases/${fixture.release}/`));
  await page.goto('/manage/management/releases/catalog/versions/');
  await expect(page.getByRole('heading', {name: 'All versions', exact: true})).toBeVisible();
  await expect(page.getByRole('link', {name: 'New release version', exact: true})).toHaveCount(0);
  const accessibility = await new AxeBuilder({page}).include('main').withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze();
  expect(accessibility.violations).toEqual([]);
  await page.evaluate(() => document.documentElement.style.fontSize = '200%');
  for (const width of [1280, 768, 390]) {
    await page.setViewportSize({width, height: 900});
    await expect(page.getByRole('heading', {name: 'All versions', exact: true})).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    await page.screenshot({path: testInfo.outputPath(`catalog-index-large-text-${width}.png`), fullPage: true});
  }
  await page.evaluate(() => document.documentElement.style.fontSize = '');
  await page.setViewportSize({width: 1280, height: 900});
  for (const [language, label] of [['en', 'All versions'], ['es', 'Todas las versiones'], ['pt-br', 'Todas as versões']]) {
    await openPreferences(page);
    await page.locator('#language-select').selectOption(language);
    await submitAndWait(page, page.locator('.language-selector button[type=submit]'));
    await expect(page.getByRole('heading', {name: label, exact: true})).toBeVisible();
    await page.screenshot({path: testInfo.outputPath(`catalog-index-${language}.png`), fullPage: true});
  }
  expect(errors).toEqual([]);
});
