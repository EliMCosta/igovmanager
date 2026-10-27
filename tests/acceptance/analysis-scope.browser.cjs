const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
const reports = [];
(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    for (const width of [390, 768, 1440]) {
      const context = await browser.newContext({viewport: {width, height: 1000}, locale: 'en-US'});
      await context.addCookies([{name:'sessionid', value:data.session, url:data.base}, {name:'django_language', value:'en', url:data.base}]);
      await context.route('**/static/**', route => {
        const path = '/app' + new URL(route.request().url()).pathname;
        return fs.existsSync(path) ? route.fulfill({path}) : route.fulfill({status:404,body:''});
      });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      const visit = async path => expect((await page.goto(data.base+path)).status(), path).toBe(200);
      const open = async () => {
        const summary = page.locator('[data-analysis-selector] summary');
        await summary.focus(); await page.keyboard.press('Enter');
        await expect(page.locator('[data-analysis-form]')).toBeVisible();
      };
      const apply = async (unit, mode='subtree') => {
        await page.locator('#management-unit-scope').selectOption(unit);
        if (await page.locator('#analysis-mode').isVisible()) await page.locator('#analysis-mode').selectOption(mode);
        await page.locator('[data-analysis-form] button[type=submit]').focus();
        await Promise.all([page.waitForEvent('framenavigated', f => f === page.mainFrame()), page.keyboard.press('Enter')]);
        await page.waitForLoadState('domcontentloaded');
      };
      const initial = data.services+'?scope_unit='+data.units.tic+'&scope_mode=own';
      await visit(initial);
      await open();
      await page.locator('#analysis-unit-search').fill('TIC');
      await expect(page.locator('#management-unit-scope option[value="'+data.units.adm+'"]')).toHaveCount(0);
      await page.locator('#analysis-unit-search').fill('');
      await page.locator('[name=scope_inactive]').check();
      await expect(page.locator('#management-unit-scope option[value="'+data.units.leaf+'"]')).toHaveCount(1);
      await page.screenshot({path:`/screenshots/${name}-${width}-selector.png`,fullPage:true});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1), 'horizontal overflow').toBe(true);
      fs.writeFileSync(`/screenshots/${name}-${width}-accessibility-tree.yml`, await page.locator('[data-analysis-selector]').ariaSnapshot());
      const axe = await new AxeBuilder({page}).include('[data-analysis-selector]').analyze();
      reports.push({name,width,violations:axe.violations});
      expect(axe.violations).toEqual([]);
      const second = await context.newPage();
      await second.goto(data.base+initial);
      await apply(data.units.adm);
      await second.reload();
      expect(new URL(second.url()).searchParams.get('scope_unit')).toBe(data.units.tic);
      await visit(initial); await open(); await apply(data.units.root,'own');
      expect(new URL(page.url()).searchParams.get('scope_unit')).toBe(data.units.root);
      expect(new URL(page.url()).searchParams.get('scope_mode')).toBe('own');
      await page.reload();
      await page.goBack(); await page.goForward();
      expect(new URL(page.url()).searchParams.get('scope_mode')).toBe('own');
      await visit(data.detail+'?scope_unit='+data.units.tic);
      await expect(page.locator('.analysis-selector-flag')).toHaveText('Record outside this scope');
      await open();
      await expect(page.locator('.analysis-note').filter({hasText:'outside your current'})).toBeVisible();
      await visit(data.edit+'?scope_unit='+data.units.tic);
      const editedName = page.locator('input[name=name]');
      await editedName.fill('Unsaved service name');
      await open();
      await page.locator('#management-unit-scope').selectOption(data.units.adm);
      const scopePrompt = page.waitForEvent('dialog');
      const changeScope = page.locator('[data-analysis-form] button[type=submit]').click();
      const discardScope = await scopePrompt;
      expect(discardScope.type()).toBe('confirm');
      await discardScope.dismiss();
      await changeScope;
      await expect(editedName).toHaveValue('Unsaved service name');
      expect(new URL(page.url()).pathname).toBe(data.edit);
      page.once('dialog', dialog => dialog.accept());
      await visit(data.indicators+'?scope_unit='+data.units.tic);
      await expect(page.locator('#list-filter-scope-content option:checked')).toHaveText(/^Units and organizational \(\d+\)$/);
      await page.locator('.filter-options summary').click();
      await Promise.all([page.waitForURL(/scope_content=institutional/), page.locator('#list-filter-scope-content').selectOption('institutional')]);
      await page.screenshot({path:`/screenshots/${name}-${width}-institutional.png`,fullPage:true});
      for (const [language,label] of [['pt-br','Escopo de análise'],['es','Ámbito de análisis'],['en','Analysis scope']]) {
        await context.addCookies([{name:'django_language',value:language,url:data.base}]);
        await visit(initial); await expect(page.locator('[data-analysis-selector] summary span')).toHaveText(label);
      }
      await open();
      await page.evaluate(() => document.documentElement.style.zoom = '2');
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1)).toBe(true);
      await page.screenshot({path:`/screenshots/${name}-${width}-zoom.png`,fullPage:true});
      await page.evaluate(() => document.documentElement.style.zoom = '');
      await page.keyboard.press('Escape');
      await expect(page.locator('[data-analysis-selector] summary')).toBeFocused();
      expect(errors).toEqual([]);
      await context.close();
      // A native form provides the same selection semantics without JavaScript.
      const plain = await browser.newContext({javaScriptEnabled:false,viewport:{width,height:1000},locale:'en-US'});
      await plain.addCookies([{name:'sessionid',value:data.session,url:data.base},{name:'django_language',value:'en',url:data.base}]);
      const plainPage = await plain.newPage();
      await plainPage.goto(data.base+initial);
      await plainPage.locator('[data-analysis-selector] summary').click();
      await plainPage.locator('#management-unit-scope').selectOption(data.units.root);
      await plainPage.locator('#analysis-mode').selectOption('own');
      await Promise.all([plainPage.waitForEvent('framenavigated', f => f === plainPage.mainFrame()),plainPage.locator('[data-analysis-form] button[type=submit]').click()]);
      expect(new URL(plainPage.url()).searchParams.get('scope_mode')).toBe('own');
      await plainPage.goto(data.base+data.edit+'?scope_unit='+data.units.tic);
      await plainPage.locator('input[name=name]').fill('No-JS unsaved service');
      await plainPage.locator('[data-analysis-selector] summary').click();
      await plainPage.locator('#management-unit-scope').selectOption(data.units.adm);
      const [opened] = await Promise.all([plain.waitForEvent('page'),plainPage.locator('[data-analysis-form] button[type=submit]').click()]);
      await opened.waitForLoadState('domcontentloaded');
      expect(new URL(opened.url()).searchParams.get('scope_unit')).toBe(data.units.adm);
      await expect(plainPage.locator('input[name=name]')).toHaveValue('No-JS unsaved service');
      await plain.close();
      console.log(`${name} ${width}: keyboard, scope, tabs, history, locales, zoom, axe and no-JS passed`);
    }
    await browser.close();
  }
  fs.writeFileSync('/screenshots/accessibility.json',JSON.stringify(reports,null,2));
})().catch(error => { console.error(error); process.exit(1); });
