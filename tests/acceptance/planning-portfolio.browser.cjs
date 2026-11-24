const {chromium, expect} = require('@playwright/test');
const { submitAndWait } = require('./helpers');
const fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({locale:'en-US', viewport:{width:1440,height:1000}});
    await context.addCookies([{name:'sessionid', value:data.session, url:data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(new URL(data.planURL, data.base).href);
    await page.getByRole('link', {name:data.labels.associate, exact:true}).click();
    await page.getByRole('link', {name:data.labels.createPortfolio, exact:true}).click();
    await expect(page.locator('#id_title')).toHaveValue(data.title);
    await expect(page.locator('#id_planned_start')).toHaveValue(data.start);
    await expect(page.locator('#id_planned_end')).toHaveValue(data.end);
    await submitAndWait(page, page.getByRole('button', {name:'Create and associate portfolio', exact:true}));
    await expect(page.getByRole('heading', {name:data.labels.associatedPlan})).toBeVisible();
    const portfolioURL = page.url();
    const sidebar = page.locator('.sidebar');
    await expect(sidebar.getByRole('link', {name:'Portfolio management', exact:true})).toHaveCount(0);
    await sidebar.getByRole('link', {name:'Projects', exact:true}).click();
    const programs = page.locator('details').filter({has:page.locator('summary', {hasText:'Programs and portfolios'})});
    await programs.locator('summary').click();
    // Links carry the organizational analysis scope query.
    await expect(programs.locator(`a[href^="${new URL(portfolioURL).pathname}?"]`)).toBeVisible();
    await page.goto(new URL(data.projectURL, data.base).href);
    await expect(page.locator('#id_manager')).toHaveValue(String(data.manager));
    await page.locator('#id_code').fill('UI-TACT-PROJECT');
    await submitAndWait(page, page.getByRole('button', {name:'Create and bind project', exact:true}));
    await expect(page).toHaveURL(/\/manage\/portfolio\/projects\/[a-f0-9-]+\/(\?[^#]*)?$/);
    await page.goto(portfolioURL);
    await page.getByRole('link', {name:'List', exact:true}).click();
    await expect(page.locator('[aria-label="Executive summary"] strong').first()).toHaveText('1');
    await expect(page.getByRole('link').filter({hasText:'UI-TACT-PROJECT'}).first()).toBeVisible();
    for (const width of [1440,390]) {
      await page.setViewportSize({width,height:900});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await page.screenshot({path:`/artifacts/planning-portfolio-${width}.png`, fullPage:true});
    }
    expect(errors).toEqual([]);
    console.log('Tactical plan → portfolio → project: prefill, confirmation, link and count validated.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exit(1);});
