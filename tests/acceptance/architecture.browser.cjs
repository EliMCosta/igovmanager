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
    const response = await page.goto(new URL(path,data.base).href);
    expect(response.status()).toBe(200);
    await expect(page.locator('h1')).toBeVisible();
  }
  async function accessibility() {
    const report = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa']).analyze();
    expect(report.violations.map(v=>({id:v.id,targets:v.nodes.map(n=>n.target)}))).toEqual([]);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  try {
    expect(data.list).toBe('/manage/governance/architecture/');
    await go(data.list);
    const architectureLink = page.locator('[data-navigation-section="governance"] a').filter({hasText: /architecture/i});
    await expect(architectureLink).toHaveAttribute('href', new RegExp('^' + data.list + '(\\?|$)'));
    await expect(page.locator('[data-navigation-section="management"] a[href^="' + data.list + '"]')).toHaveCount(0);
    await architectureLink.click();
    await expect(page).toHaveURL(url => url.pathname === data.list);
    await go(data.verify);
    await page.locator('[name=evidence]').fill('   ');
    await page.locator('.form-actions-sticky button[type=submit]').click();
    await expect(page.locator('.error-summary')).toBeVisible();
    await page.screenshot({path:'/artifacts/verification-error.png',fullPage:true});
    await page.locator('[name=evidence]').fill('Process checked by IT with the responsible unit.');
    await page.locator('.form-actions-sticky button[type=submit]').click();
    await expect(page).toHaveURL(url => url.pathname === data.detail);
    await go(data.import);
    await page.locator('#id_unit').selectOption(data.unit);
    await page.locator('[name=content]').fill('kind,code,title,description,source_evidence,next_review\nPROCESS,CSV-BROWSER,Institutional service desk,Request analysis,Interview with owner,2030-01-01\n');
    await page.locator('main form.panel button[type=submit]').first().click();
    await expect(page.locator('input[name=preview_digest]')).not.toHaveValue('');
    await page.locator('button[name=confirm]').click();
    await expect(page.locator('h1')).toHaveText('Architecture elements');
    for (const key of ['list','detail','edit','matrices']) {
      await page.setViewportSize({width:1440,height:1000});
      await go(data[key]);
      if(key==='matrices') await expect(page.locator('#topology-graph')).toHaveAttribute('aria-busy','false');
      await accessibility();
      await page.screenshot({path:`/artifacts/${key}-desktop.png`,fullPage:true});
      await page.setViewportSize({width:390,height:844});
      await accessibility();
      await page.keyboard.press('Tab');
      expect(await page.evaluate(()=>document.activeElement !== document.body)).toBe(true);
      await page.screenshot({path:`/artifacts/${key}-mobile.png`,fullPage:true});
    }
    await page.setViewportSize({width:1440,height:1000});
    await page.evaluate(()=>{document.documentElement.style.zoom='2'});
    await accessibility();
    await page.screenshot({path:'/artifacts/matrices-zoom.png',fullPage:true});
    for (const locale of ['en','es','pt-br']) {
      await context.addCookies([{name:'django_language',value:locale,url:data.base}]);
      await go(data.list);
      await expect(page.locator('h1')).toContainText(locale==='es'?'arquitect':locale==='en'?'Architecture':'arquitet');
    }
    expect(errors).toEqual([]);
    console.log('Architecture verification, CSV preview/import, keyboard, mobile, zoom, translations and axe checks passed.');
  } catch(error) {
    await page.screenshot({path:'/artifacts/failure.png',fullPage:true});
    console.error(page.url());
    console.error((await page.locator('main').innerText()).slice(-6000));
    throw error;
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1)});
