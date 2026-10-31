const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

(async () => {
  const data = JSON.parse(fs.readFileSync(0, 'utf8'));
  for (const [name, engine] of Object.entries({chromium, firefox, webkit})) {
    const browser = await engine.launch();
    const context = await browser.newContext({baseURL:data.baseURL, locale:'en-US', reducedMotion:'reduce', viewport:{width:320,height:960}});
    await context.addCookies([{name:'sessionid', value:data.session, url:data.baseURL}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
      await page.goto(data.tasks);
      await page.evaluate(() => document.documentElement.style.setProperty('font-size','200%','important'));
      const row = page.locator('tr').filter({has:page.locator(`[data-bulk-item][value="${data.task}"]`)});
      const link = row.locator('.record-link');
      const checkbox = row.locator('[data-bulk-item]');
      await expect(link).toBeVisible();
      for (const width of [320, 390]) {
        await page.setViewportSize({width, height:960});
        for (const theme of ['light','dark']) {
          await page.evaluate(theme => { document.documentElement.dataset.theme = theme; document.documentElement.dataset.density = 'compact'; }, theme);
          const geometry = await page.evaluate(element => {
            const cell = element.closest('td').getBoundingClientRect();
            return {width:cell.width, document:document.documentElement.scrollWidth, viewport:innerWidth};
          }, await link.elementHandle());
          expect(geometry.width, `${name}/${width}/${theme}: readable title`).toBeGreaterThanOrEqual(180);
          expect(geometry.document, `${name}/${width}/${theme}: no horizontal overflow`).toBeLessThanOrEqual(geometry.viewport + 1);
        }
      }
      await page.setViewportSize({width:320,height:960});
      await checkbox.focus();
      await page.keyboard.press('Space');
      await expect(checkbox).toBeChecked();
      await expect(page.locator('[data-bulk-form]')).toBeVisible();
      await page.keyboard.press('Space');
      await expect(checkbox).not.toBeChecked();
      const menu = page.locator('[data-sidebar-toggle]');
      await menu.focus();
      await page.keyboard.press('Enter');
      await expect(menu).toHaveAttribute('aria-expanded','true');
      await page.keyboard.press('Escape');
      await expect(menu).toHaveAttribute('aria-expanded','false');

      // A short viewport must release the header and its scroll offset, then restore both on resize.
      await page.setViewportSize({width:320,height:320});
      const topbar = page.locator('.topbar');
      await expect(topbar).toHaveAttribute('data-unpinned','');
      expect(await topbar.evaluate(el => getComputedStyle(el).position)).toBe('relative');
      expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--gov-topbar-occlusion').trim())).toBe('0px');
      const summary = page.locator('[data-analysis-selector] > summary');
      await summary.focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('[data-analysis-selector]')).toHaveAttribute('open','');
      const apply = page.locator('[data-analysis-form] button[type=submit]');
      await apply.scrollIntoViewIfNeeded();
      await expect(apply).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(summary).toBeFocused();
      await expect(page.locator('[data-analysis-selector]')).not.toHaveAttribute('open','');
      await page.setViewportSize({width:320,height:960});
      await expect(topbar).not.toHaveAttribute('data-unpinned','');
      expect(await topbar.evaluate(el => getComputedStyle(el).position)).toBe('sticky');
      await page.setViewportSize({width:390,height:1000});
      await page.evaluate(() => { document.documentElement.style.fontSize = ''; document.documentElement.style.zoom = '2'; });
      await summary.focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('[data-analysis-selector]')).toHaveAttribute('open','');
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${name}: zoomed scope`).toBe(true);
      await page.keyboard.press('Escape');
      await page.evaluate(() => { document.documentElement.style.zoom = ''; document.documentElement.style.setProperty('font-size','200%','important'); });
      await page.setViewportSize({width:320,height:960});
      const audit = await new AxeBuilder({page}).include('main').include('.topbar').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(audit.violations, `${name}: accessibility`).toEqual([]);
      await row.scrollIntoViewIfNeeded();
      await page.screenshot({path:`/screenshots/${name}-320-text200.png`});
      await page.goto(`${data.finance}?year=2024`);
      await page.evaluate(() => document.documentElement.style.setProperty('font-size','200%','important'));
      const finance = await page.evaluate(() => ({
        width:innerWidth, document:document.documentElement.scrollWidth,
        cards:[...document.querySelectorAll('main .metric-card')].map(el => ({
          right:el.getBoundingClientRect().right, width:el.getBoundingClientRect().width,
          clipped:el.scrollWidth > el.clientWidth + 1,
        })),
      }));
      expect(finance.cards).toHaveLength(4);
      expect(finance.document, `${name}: finance overview overflow`).toBeLessThanOrEqual(finance.width + 1);
      expect(finance.cards.every(card => card.right <= finance.width + 1 && card.width >= 180)).toBe(true);
      expect(finance.cards.some(card => card.clipped), `${name}: clipped metric`).toBe(false);
      const financeAudit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(financeAudit.violations, `${name}: finance accessibility`).toEqual([]);
      if (name === 'chromium') {
        await page.evaluate(() => window.scrollTo({top:0, behavior:'instant'}));
        const bounds = await page.locator('main .grid.grid-cols-12.gap-4').first().evaluate(el => {
          const rect = el.getBoundingClientRect();
          return {x:rect.x + scrollX, y:rect.y + scrollY, width:rect.width, height:rect.height};
        });
        await page.screenshot({path:'/screenshots/finance-full.png', fullPage:true});
        fs.writeFileSync('/screenshots/finance-bounds.json', JSON.stringify(bounds));
      }
      expect(errors, `${name}: page errors`).toEqual([]);
    } finally {
      await context.close();
      await browser.close();
    }
  }
})().catch(error => {console.error(error);process.exit(1)});
