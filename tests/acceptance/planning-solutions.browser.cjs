const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const data = JSON.parse(require('fs').readFileSync(0,'utf8'));
(async () => {
 const browser = await chromium.launch();
 const context = await browser.newContext({viewport:{width:1440,height:1000},locale:'en-US'});
 const page = await context.newPage(); const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await context.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
 try {
  expect((await page.goto(new URL(data.detail,data.base).href)).status()).toBe(200);
  await page.goto(new URL(data.select,data.base).href);
  await page.locator('[name=option]').selectOption(data.option);
  await page.locator('[name=reason]').fill('Existing capability is adequate, with measurable targets for the units served.');
  await page.locator('.form-actions-sticky button[type=submit]').click();
  await expect(page).toHaveURL(u=>u.pathname===data.detail);
  await expect(page.getByRole('link',{name:'Break down into actions'})).toBeVisible();
  for (const width of [1440,768,390]) {
   await page.setViewportSize({width,height:1000});
   expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
   const axe=await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa']).analyze();
   expect(axe.violations.map(v=>({id:v.id,targets:v.nodes.map(n=>n.target)}))).toEqual([]);
   await page.screenshot({path:`/artifacts/solution-${width}.png`,fullPage:true});
  }
  await page.getByRole('link',{name:'Break down into actions'}).focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('[name=solution]')).toHaveValue(data.detail.split('/').filter(Boolean).at(-1));
  await expect(page.locator('[name=title]')).toHaveValue('');
  // The goal and objective come chosen, so the dates are suggested for review (R9-PLAN-05, R10-PLAN-01).
  await expect(page.locator('#id_planned_start_helptext')).toContainText('Review before saving.');
  await context.clearCookies();
  await context.addCookies([{name:'sessionid',value:data.outsider,url:data.base}]);
  expect([403,404]).toContain((await page.goto(new URL(data.detail,data.base).href)).status());
  expect(errors).toEqual([]);
 } catch(e) {
  await page.screenshot({path:'/artifacts/failure.png',fullPage:true});
  console.error(await page.locator('main').innerText()); throw e;
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
