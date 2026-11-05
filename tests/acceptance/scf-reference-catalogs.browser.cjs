const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const evidence = [];
  try {
    const context = await browser.newContext({baseURL: data.base, locale: data.language, viewport:{width:1440,height:1000}, reducedMotion:'reduce'});
    await context.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const go = async path => {
      const response = await page.goto(path);
      expect(response.status(),path).toBe(200);
    };
    const check = async name => {
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      const axe = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(axe.violations.map(v=>({id:v.id,nodes:v.nodes.map(n=>n.target)}))).toEqual([]);
      await page.screenshot({path:`${data.artifacts}/${name}.png`,fullPage:true});
      evidence.push({name,path:new URL(page.url()).pathname,width:page.viewportSize().width,axeViolations:axe.violations.length});
    };
    await go(data.catalog);
    await expect(page.getByRole('heading',{name:data.heading,exact:true})).toBeVisible();
    await page.locator('#scf-query').fill('R-AC-1');
    await page.locator('#scf-query').press('Enter');
    await page.waitForURL(/q=R-AC-1/);
    await expect(page.locator('tbody tr')).toHaveCount(1);
    const referenceLink=page.locator('tbody a').first();
    await referenceLink.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('h1')).toContainText('R-AC-1');
    await page.locator('#likelihood').selectOption('Unlikely');
    await page.getByRole('button',{name:data.apply,exact:true}).click();
    await page.waitForURL(/likelihood=Unlikely/);
    await expect(page.locator('tbody tr').first()).toContainText('Unlikely');
    const next = page.locator('.list-pagination a[href*="page=2"]').first();
    const firstCode = await page.locator('tbody tr').first().locator('td').first().innerText();
    await next.click();
    await page.waitForURL(/page=2/);
    expect(await page.locator('tbody tr').first().locator('td').first().innerText()).not.toBe(firstCode);
    await go(data.catalog);
    await page.locator('#scf-query').fill('no-such-reference');
    await page.locator('#scf-query').press('Enter');
    await page.waitForURL(/q=no-such-reference/);
    await expect(page.locator('tbody a')).toHaveCount(0);
    await page.locator('#scf-query').fill('');
    await page.locator('details.filter-options summary').focus();
    await page.keyboard.press('Enter');
    await page.locator('#scf-edition').selectOption('2026.3');
    await page.locator('#scf-grouping').selectOption('Access Control');
    await page.getByRole('button',{name:data.apply,exact:true}).click();
    await page.waitForURL(/grouping=Access/);
    await expect(page.locator('tbody tr')).toHaveCount(5);
    for (const width of [1440,768,390,320]) {
      await page.setViewportSize({width,height:1000});
      await go(data.catalog);
      await check(`catalog-${width}`);
      await go(data.detail);
      await check(`risk-reference-${width}`);
      await go(data.threat);
      await check(`threat-reference-${width}`);
    }
    await page.setViewportSize({width:1440,height:1000});
    await go(data.control);
    await expect(page.locator('#control-scf-references')).toBeVisible();
    await check('control-references');
    await go(data.edit);
    const tab=page.locator('[data-form-sections-nav] a[href="#id_scf_risks_section"]');
    await tab.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#id_scf_risks_section')).toBeVisible();
    for (const [field,code,id] of [['scf_risks','R-AC-1',data.riskId],['scf_threats','NT-1',data.threatId]]) {
      const input=page.locator(`#id_${field}_picker`).getByRole('combobox');
      await input.fill(code);
      // Code prefixes can match NT-1 and NT-10; select the intended visible option by keyboard.
      const active=page.locator(`#id_${field}_popup .active[data-value]`);
      for (let step=0; step<50; step++) {
        if (await active.count() && await active.getAttribute('data-value')===id) break;
        await input.press('ArrowDown');
      }
      await expect(active).toHaveAttribute('data-value',id);
      await input.press('Enter');
      await expect(page.locator(`#id_${field}`)).toHaveValues([id]);
    }
    await check('risk-reference-selectors');
    await page.setViewportSize({width:320,height:1000});
    await check('risk-reference-selectors-320');
    await page.getByRole('button',{name:data.save,exact:true}).click();
    await page.waitForURL(url=>url.pathname===data.risk);
    await expect(page.locator('#risk-scf-references')).toBeVisible();
    await check('risk-references-saved-320');
    await page.reload();
    await expect(page.locator('#risk-scf-references').locator('..')).toContainText('R-AC-1');
    expect(errors).toEqual([]);
    fs.writeFileSync(`${data.artifacts}/evidence.json`,JSON.stringify({language:data.language,evidence,pageErrors:errors},null,2));
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
