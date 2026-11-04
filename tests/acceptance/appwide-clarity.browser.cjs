const fs = require('fs');
const {chromium, firefox, webkit, expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

async function noOverflow(page) {
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
}

(async () => {
  const completed = [];
  for (const [name, engine] of Object.entries({chromium, firefox, webkit})) {
    const browser = await engine.launch();
    const context = await browser.newContext({locale:'en-US', viewport:{width:320,height:900}, reducedMotion:'reduce'});
    await context.addCookies([{name:'sessionid', value:data.session, url:data.base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
      await page.goto(data.base + data.help);
      const topics = page.locator('.help-center > section[aria-labelledby] > details');
      await expect(topics).toHaveCount(22);
      await expect(topics.first()).not.toHaveAttribute('open', '');
      await topics.first().locator('summary').focus();
      await page.keyboard.press('Enter');
      await expect(topics.first()).toHaveAttribute('open', '');
      await topics.first().getByRole('link', {name:'Back to index', exact:true}).focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('#index')).toBeFocused();
      const search = page.locator('[data-help-filter]');
      await search.fill('no-match-938465');
      await expect(page.locator('[data-help-empty]')).toBeVisible();
      await search.fill('baseline');
      await expect(page.locator('#compliance').locator('xpath=ancestor::section')).toBeVisible();
      await search.fill('');
      await page.goto(data.base + data.help + '#planning');
      await expect(page.locator('#planning').locator('xpath=ancestor::details')).toHaveAttribute('open', '');
      await noOverflow(page);

      const noScripts = await browser.newContext({locale:'en-US', javaScriptEnabled:false, viewport:{width:320,height:900}});
      await noScripts.addCookies([{name:'sessionid', value:data.session, url:data.base}]);
      const fallback = await noScripts.newPage();
      await fallback.goto(data.base + data.help);
      const first = fallback.locator('.help-center > section > details').first();
      await first.locator('summary').click();
      await expect(first).toHaveAttribute('open', '');
      await fallback.goto(data.base + data.help + '#planning');
      await expect(fallback.locator('#planning').locator('xpath=ancestor::details')).toHaveAttribute('open', '');
      await noScripts.close();

      await page.goto(data.base + data.services + '?q=Example&sort=name&scope_unit=all&scope_mode=subtree&scope_content=local');
      const cards = page.locator('.operational-table');
      await expect(cards.locator('.record-link', {hasText:'Example service'})).toBeVisible();
      await expect(cards.locator('thead .ui-sort-link').first()).toBeVisible();
      await expect.poll(() => cards.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      await Promise.all([page.waitForURL(/sort=-name/), cards.locator('thead .ui-sort-link').first().click()]);
      const sorted = new URL(page.url()).searchParams;
      expect(sorted.get('q')).toBe('Example');
      expect(sorted.get('scope_unit')).toBe('all');
      await noOverflow(page);

      await page.goto(data.base + data.process);
      const sections = page.locator('.process-section-navigation');
      await expect(sections).not.toHaveAttribute('open', '');
      await sections.locator('summary').focus();
      await page.keyboard.press('Enter');
      await sections.getByRole('link', {name:'Execution', exact:true}).click();
      await expect(page.locator('#execution')).toBeInViewport();
      await noOverflow(page);

      await page.goto(data.base + data.serviceManagement);
      const tabs = page.getByRole('navigation', {name:'Service management', exact:true});
      await expect(tabs).toHaveClass(/ui-tabs-line/);
      await tabs.getByRole('link').last().focus();
      await expect(tabs.getByRole('link').last()).toBeInViewport();
      await noOverflow(page);

      await page.goto(data.base + data.role);
      const groups = page.locator('.role-capability-group');
      expect(await groups.count()).toBeGreaterThan(1);
      await expect(groups.first()).not.toHaveAttribute('open', '');
      await groups.first().locator('summary').focus();
      await page.keyboard.press('Enter');
      await expect(groups.first().locator('li').first()).toBeVisible();
      await expect(page.getByRole('heading',{name:'Preserved assignments'})).toBeVisible();
      await noOverflow(page);

      for (const route of [data.matrix, data.audit, data.financeImport]) {
        await page.goto(data.base + route);
        await noOverflow(page);
      }
      const file = page.locator('input[type=file]');
      expect(await file.evaluate(el => el.getBoundingClientRect().right <= innerWidth + 1)).toBe(true);

      await page.goto(data.base + data.notificationSettings);
      const delivery = page.locator('.notification-settings-table select').first();
      const deliveryName = await delivery.getAttribute('name');
      expect(await delivery.evaluate(el => el.getBoundingClientRect().width >= 200)).toBe(true);
      await delivery.selectOption('OFF');
      await Promise.all([page.waitForNavigation(), page.getByRole('button', {name:'Save', exact:true}).click()]);
      await page.goto(data.base + data.notificationSettings);
      await expect(page.locator(`select[name="${deliveryName}"]`)).toHaveValue('OFF');
      await noOverflow(page);

      await page.goto(data.base + data.public);
      const header = await page.evaluate(() => {
        const brand = document.querySelector('.public-brand').getBoundingClientRect();
        const tools = document.querySelector('.public-header-tools').getBoundingClientRect();
        return {separate:brand.bottom <= tools.top + 1 || brand.right <= tools.left + 1};
      });
      expect(header.separate).toBe(true);
      await noOverflow(page);

      for (const width of [320,390,1440]) {
        await page.setViewportSize({width,height:900});
        for (const route of [data.help, data.services, data.processes, data.serviceManagement, data.role, data.notificationSettings, data.public]) {
          await page.goto(data.base + route);
          await noOverflow(page);
          const report = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
          expect(report.violations.map(v => ({id:v.id,targets:v.nodes.map(n=>n.target)})), `${name} ${width} ${route}`).toEqual([]);
        }
      }
      expect(errors).toEqual([]);
      completed.push(name);
      console.log('PASSED', name);
    } finally { await browser.close(); }
  }
  fs.writeFileSync('/artifacts/appwide-clarity.json', JSON.stringify({engines:completed}));
})().catch(error => { console.error(error); process.exitCode=1; });
