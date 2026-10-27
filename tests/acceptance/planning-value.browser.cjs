/* Isolated live-server journey: solution selection and accountable outcome verification. */
const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({viewport:{width:1440,height:1000},locale:'en-US'});
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await context.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
  async function go(path) {
    const response = await page.goto(new URL(path, data.base).href);
    expect(response.status()).toBe(200);
  }
  async function save(values) {
    for (const [name,value] of Object.entries(values)) {
      const field = page.locator(`.form-panel [name="${name}"]`);
      if (await field.evaluate(el => el.tagName) === 'SELECT') await field.selectOption(value);
      else await field.fill(value);
    }
    await page.locator('.form-actions-sticky button[type="submit"]').click();
    await expect(page.locator('.error-summary')).toHaveCount(0);
  }
  try {
    await go(data.detail);
    await page.screenshot({path:'/artifacts/need-desktop.png',fullPage:true});
    const accessibility = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa']).analyze();
    expect(accessibility.violations.map(v => ({id:v.id,targets:v.nodes.map(n=>n.target)}))).toEqual([]);
    await go(data.solution);
    await expect(page.locator("main")).toContainText("Selected");
    await page.keyboard.press("Tab");
    await page.screenshot({path:"/artifacts/solution-desktop.png",fullPage:true});
    for (const width of [768,390]) {
      await page.setViewportSize({width,height:844});
      await expect(page.locator('h1')).toBeVisible();
      expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.screenshot({path:`/artifacts/need-${width}.png`,fullPage:true});
    }
    await go(data.review);
    await save({measurement:data.measurement,outcome:'MET',analysis:'The approved measurement confirms the improvement for users.'});
    await expect(page).toHaveURL(url => url.pathname === data.detail);
    await expect(page.locator('main')).toContainText('The approved measurement confirms the improvement');
    await go(data.benefit);
    expect(await page.title()).not.toContain('<');
    await page.getByRole('link',{name:'Review realized benefit',exact:true}).click();
    await save({measurement:data.measurement,outcome:'MET',analysis:'Operational acceptance and benefit confirmed.'});
    await expect(page).toHaveURL(url => url.pathname === data.benefit);
    await expect(page.locator('main')).toContainText('Operational acceptance and benefit confirmed.');
    await page.screenshot({path:'/artifacts/benefit-mobile.png',fullPage:true});
    await go(data.list);
    await page.locator('#list-filter-q').fill(data.title);
    await Promise.all([page.waitForNavigation(), page.locator('#list-filter-q').press('Enter')]);
    await expect(page.locator('.ui-table tbody tr')).toHaveCount(1);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({path:'/artifacts/needs-mobile.png',fullPage:true});
    expect(errors).toEqual([]);
    console.log('Desktop, tablet and mobile: solution decision, outcome review, search and accessibility passed.');
  } catch(error) {
    await page.screenshot({path:'/artifacts/value-failure.png',fullPage:true});
    console.error(page.url());
    console.error((await page.locator('main').innerText()).slice(-6000));
    throw error;
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1)});
