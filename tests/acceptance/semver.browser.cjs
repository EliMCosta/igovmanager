const { chromium, expect } = require('@playwright/test');
const {submitAndWait} = require('./helpers');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({viewport: {width: 1440, height: 1000}, locale: 'en-US'});
  await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('dialog', dialog => dialog.accept());
  try {
    const go = async () => {
      const response = await page.goto(new URL(data.path, data.base).href);
      expect(response.status()).toBe(200);
    };
    await go();
    const form = page.locator('form').filter({has: page.locator('input[name="label"]')});
    await expect(form.locator('input[name="label"]')).toHaveValue('1.0.1');
    await page.getByText('Suggest a version', {exact: true}).click();
    await page.locator('[data-semver-origin]').fill('1.0.0');
    await page.locator('[data-semver-change]').selectOption('minor');
    await page.locator('[data-semver-phase]').selectOption('beta');
    await page.getByRole('button', {name: 'Use suggestion', exact: true}).focus();
    await page.keyboard.press('Enter');
    await expect(form.locator('input[name="label"]')).toHaveValue('1.1.0-beta.1');
    await expect(form.locator('input[name="label"]')).toBeFocused();
    for (const width of [1440, 390]) {
      await page.setViewportSize({width, height: 1000});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      const report = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
      expect(report.violations.map(v => ({id:v.id, nodes:v.nodes.map(n=>n.target)}))).toEqual([]);
      await page.screenshot({path: `${data.artifacts}/semver-${width}.png`, fullPage:true});
    }
    await submitAndWait(page, form.locator('button[type="submit"]'));
    await expect(page).toHaveURL(/records\/versions\//);
    await go();
    await form.locator('input[name="label"]').fill('1.1.0-beta.1');
    await submitAndWait(page, form.locator('button[type="submit"]'));
    await expect(page.getByText('This version already exists for this item.', {exact:true}).first()).toBeVisible();
    await expect(form.locator('input[name="label"]')).toHaveValue('1.1.0-beta.1');
    expect(errors).toEqual([]);
    const nojs = await browser.newContext({javaScriptEnabled:false});
    await nojs.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
    const plain = await nojs.newPage();
    await plain.goto(new URL(data.path,data.base).href);
    await plain.locator('input[name="label"]').fill('1.1.0');
    await plain.locator('form').filter({has:plain.locator('input[name="label"]')}).locator('button[type="submit"]').click();
    await expect(plain).toHaveURL(/records\/versions\//);
    await nojs.close();
    const contenders = await Promise.all([context.newPage(), context.newPage()]);
    await Promise.all(contenders.map(async candidate => {
      candidate.on('dialog', dialog => dialog.accept());
      await candidate.goto(new URL(data.path, data.base).href);
      await candidate.locator('input[name="label"]').fill('2.0.0');
    }));
    await Promise.all(contenders.map(candidate => Promise.all([
      candidate.waitForNavigation(),
      candidate.locator('form').filter({has: candidate.locator('input[name="label"]')})
        .locator('button[type="submit"]').click(),
    ])));
    const conflicts = await Promise.all(contenders.map(candidate => candidate
      .getByText('This version already exists for this item.', {exact: true}).count()));
    expect(conflicts.filter(count => count > 0)).toHaveLength(1);
    for (let index = 0; index < contenders.length; index++) {
      if (conflicts[index]) {
        await expect(contenders[index].locator('input[name="label"]')).toHaveValue('2.0.0');
      } else {
        await expect(contenders[index]).toHaveURL(/records\/versions\//);
      }
    }
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
