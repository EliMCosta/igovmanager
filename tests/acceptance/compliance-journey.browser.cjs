const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const results = [];
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const context = await browser.newContext({ baseURL: setup.baseURL, locale: 'en-US', reducedMotion: 'reduce' });
      await context.addCookies([{ name: 'sessionid', value: setup.managerSession, url: setup.baseURL }]);
      await context.route('**/__journey-axe.js', route => route.fulfill({ contentType: 'application/javascript', body: fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8') }));
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      for (const width of [1440, 768, 390, 320]) {
        await page.setViewportSize({ width, height: 1000 });
        for (const [surface, url] of Object.entries(setup.pages)) {
          const response = await page.goto(url);
          expect(response.status()).toBe(200);
          await expect(page.locator('main')).toBeVisible();
          await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          if (surface === 'program') {
            await expect(page.getByRole('heading', { name: 'Revision in preparation', exact: true })).toBeVisible();
            await expect(page.getByRole('heading', { name: 'Current operations', exact: true })).toBeVisible();
          }
          if (surface === 'finding') {
            await expect(page.getByRole('heading', { name: 'Correction and outstanding obligations', exact: true })).toBeVisible();
          }
          await page.addScriptTag({ url: '/__journey-axe.js' });
          const audit = await page.evaluate(async () => {
            const result = await axe.run(document.querySelector('main'), { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa'] } });
            return result.violations.map(item => ({ id: item.id, impact: item.impact, targets: item.nodes.map(node => node.target) }));
          });
          expect(audit, `${name}/${surface}/${width}`).toEqual([]);
          if ([1440, 390].includes(width)) {
            await page.screenshot({ path: `/screenshots/${name}-${surface}-${width}.png`, fullPage: true });
          }
          results.push({ browser: name, surface, width, axeViolations: audit.length });
        }
      }
      await page.goto(setup.pages.program);
      await page.evaluate(() => document.documentElement.style.setProperty('font-size', '200%', 'important'));
      await page.screenshot({ path: `/screenshots/${name}-program-text200.png`, fullPage: true });
      const overflow = await page.evaluate(() => [...document.querySelectorAll('main *')].filter(e => e.getBoundingClientRect().right > innerWidth + 1 && e.getBoundingClientRect().width > 0).slice(0, 12).map(e => ({ tag: e.tagName, cls: e.className, text: e.textContent.slice(0, 70), width: e.getBoundingClientRect().width })));
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), { message: JSON.stringify(overflow) }).toBe(true);
      const disclosure = page.getByText('Control readiness and impediments', { exact: true });
      await disclosure.focus();
      await page.keyboard.press('Enter');
      await expect(disclosure.locator('..')).toHaveAttribute('open', '');
      await page.keyboard.press('Tab');
      expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
      await page.screenshot({ path: `/screenshots/${name}-program-text200.png`, fullPage: true });
      fs.writeFileSync(`/screenshots/${name}-program-accessibility.yml`, await page.locator('main').ariaSnapshot());
      await context.addCookies([{ name: 'django_language', value: 'pt-br', url: setup.baseURL }]);
      await page.setViewportSize({ width: 390, height: 1000 });
      for (const surface of ['program', 'finding']) {
        await page.goto(setup.pages[surface]);
        await expect(page.locator('html')).toHaveAttribute('lang', 'pt-br');
        await page.screenshot({ path: `/screenshots/${name}-${surface}-pt-BR-390.png`, fullPage: true });
        fs.writeFileSync(`/screenshots/${name}-${surface}-pt-BR-accessibility.yml`, await page.locator('main').ariaSnapshot());
      }
      await context.addCookies([{ name: 'sessionid', value: setup.auditorSession, url: setup.baseURL }]);
      await page.goto(setup.pages.finding);
      await expect(page.locator('#finding-disposition form')).toHaveCount(0);
      const csrf = (await context.cookies()).find(cookie => cookie.name === 'csrftoken').value;
      const denied = await context.request.post(setup.decideURL, { headers: { 'X-CSRFToken': csrf, Referer: new URL(setup.decideURL, setup.baseURL).href }, form: { decision: 'KEEP', rationale: 'Unauthorized' } });
      expect(await denied.text()).not.toContain('CSRF verification failed');
      expect([403, 404]).toContain(denied.status());
      expect(errors).toEqual([]);
    } finally { await browser.close(); }
  }
  fs.writeFileSync('/screenshots/results.json', JSON.stringify(results, null, 2));
  console.log(`${results.length} browser/surface/width checks passed, including Axe, text resize and auditor denial.`);
})().catch(error => { console.error(error); process.exit(1); });
