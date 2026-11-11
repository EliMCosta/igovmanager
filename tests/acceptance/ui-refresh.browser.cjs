const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

// Rendered Django fixtures exercise both themes without changing application data.
(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const context = await browser.newContext({ locale: 'en-US' });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route('http://frontend.test/**', route => {
        const pathname = new URL(route.request().url()).pathname;
        const path = pathname === '/jsi18n/' ? '/fixtures/javascript-catalog.js'
          : pathname.startsWith('/static/') ? `/app${pathname}` : `/fixtures/${pathname.slice(1)}`;
        return fs.existsSync(path) ? route.fulfill({ path, ...(pathname === '/jsi18n/' ? { contentType: 'text/javascript' } : {}) })
          : route.fulfill({ status: 404, body: '' });
      });
      const fixtures = ['public', 'public-populated', 'public-single', 'public-en', 'public-es', 'catalog', 'catalog-empty', 'contracts-catalog', 'documents-catalog', 'document-detail', 'planning-detail', 'detail', 'login', 'dashboard', 'dashboard-planning', 'compliance-form', 'decision-pt-br', 'decision-en', 'decision-es', 'decision-errors', 'project-workspace', 'project-kanban', 'project-gantt', 'settings'];
      for (const theme of ['light', 'dark']) {
        await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
        for (const fixture of fixtures) {
          for (const width of [320, 390, 768, 1024, 1440, 1920]) {
            await page.setViewportSize({ width, height: 900 });
            await page.goto(`http://frontend.test/${fixture}.html`);
            await page.evaluate(() => document.fonts.ready);
            await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
            expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
              `${name}: ${fixture} ${theme} overflow at ${width}`).toBe(true);
            if (fixture.startsWith('decision-')) {
              const title = await page.locator('#id_title').boundingBox();
              const reference = await page.locator('#id_reference').boundingBox();
              const date = await page.locator('#id_decided_on').boundingBox();
              if (width >= 1440) {
                expect(title.width).toBeGreaterThan(reference.width * 1.5);
                expect(Math.abs(title.y - reference.y)).toBeLessThan(2);
                expect(date.width).toBeLessThan(reference.width);
              } else if (width <= 390) {
                expect(title.y).toBeGreaterThan(reference.y + reference.height);
              }
              const bounds = await page.locator('.form-panel').boundingBox();
              for (const field of await page.locator('.form-field > input, .form-field > select, .form-field > textarea').all()) {
                const box = await field.boundingBox();
                if (box) {
                  expect(box.x).toBeGreaterThanOrEqual(bounds.x);
                  expect(box.x + box.width).toBeLessThanOrEqual(bounds.x + bounds.width);
                }
              }
              await expect(page.locator('details.form-section')).toHaveAttribute('open');
            }
            if (fixture === 'project-gantt') {
              for (const control of await page.locator('[data-gantt-start], [data-gantt-today], [data-gantt-scale]').all()) {
                const secondary = await control.evaluate(el => el.hasAttribute('data-gantt-start'));
                if (secondary) await page.locator('[data-gantt-more] .action-menu > button').click();
                const bounds = await control.boundingBox();
                expect(bounds).not.toBeNull();
                expect(bounds.x).toBeGreaterThanOrEqual(0);
                expect(bounds.x + bounds.width).toBeLessThanOrEqual(width);
                if (secondary) await page.keyboard.press('Escape');
              }
            }
            if (fixture.startsWith('public')) {
              expect(await page.locator('.public-navigation-list').evaluate(el => getComputedStyle(el).listStyleType)).toBe('none');
              const hero = await page.locator('.public-introduction-content').boundingBox();
              const summary = await page.locator('.public-summary').boundingBox();
              if (width >= 1024) expect(summary.x).toBeGreaterThan(hero.x + hero.width);
              else expect(summary.y).toBeGreaterThanOrEqual(hero.y + hero.height);
              if (width >= 1024) {
                await expect(page.locator('#publicNav')).toBeVisible();
                await expect(page.locator('.public-navigation-toggle')).toBeHidden();
              }
              if (width >= 1024) {
                const rows = await page.locator('.public-navigation-list > li').evaluateAll(items => new Set(items.map(el => Math.round(el.getBoundingClientRect().y))).size);
                expect(rows).toBe(1);
                const header = await page.locator('.public-navigation > .page-container').boundingBox();
                const main = await page.locator('main .page-container').first().boundingBox();
                expect(Math.abs(header.x - main.x)).toBeLessThan(1);
                expect(Math.abs(header.width - main.width)).toBeLessThan(1);
              }
              // The brand shares its row with the tools down to 390px, wraps cleanly at 320px, and shows no empty scrollbar gutter.
              const brand = await page.locator('.public-brand').boundingBox();
              const tools = await page.locator('.public-header-tools').boundingBox();
              const management = await page.locator('.public-management-link').boundingBox();
              if (width >= 390) {
                expect(management.y).toBeLessThan(brand.y + brand.height);
                expect(brand.x + brand.width).toBeLessThanOrEqual(tools.x + 1);
              } else {
                expect(brand.y + brand.height).toBeLessThanOrEqual(tools.y + 1);
              }
              expect(await page.evaluate(() => document.documentElement.clientWidth - document.documentElement.scrollWidth)).toBeLessThan(1);
              await expect(page.getByRole('search')).toBeVisible();
              await expect(page.getByRole('search').locator('input[name=q]')).toBeVisible();
              if (width >= 1024) {
                const search = await page.getByRole('search').boundingBox();
                expect(search.y + search.height).toBeLessThan(900);
              }
            }
            if (name === 'chromium' && [390, 1440, 1920].includes(width)) {
              await page.screenshot({ path: `/screenshots/refresh-${fixture}-${theme}-${width}.png`, fullPage: true });
              if (fixture.startsWith('decision-') || ['public-populated', 'public-en', 'public-es', 'catalog', 'detail', 'contracts-catalog', 'documents-catalog', 'document-detail', 'planning-detail', 'login', 'compliance-form', 'dashboard', 'settings', 'project-workspace', 'project-kanban', 'project-gantt'].includes(fixture)) {
                const accessibility = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
                expect(accessibility.violations, `${fixture} ${theme}: ${JSON.stringify(accessibility.violations.map(v => ({ id: v.id, nodes: v.nodes.map(n => n.target) })))}`).toEqual([]);
              }
            }
          }
        }
      }
      // An enlarged text setting must reflow within the same field containers.
      await page.goto('http://frontend.test/login.html');
      await expect(page.locator('#id_totp')).toBeHidden();
      await page.locator('.login-totp > summary').focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('#id_totp')).toBeVisible();
      await page.keyboard.press('Tab');
      await expect(page.locator('#id_totp')).toBeFocused();
      await page.locator('#id_totp').fill('123456');
      await expect(page.locator('#id_totp')).toHaveValue('123456');
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto('http://frontend.test/decision-en.html');
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await expect(page.locator('#id_title')).toBeVisible();
      await page.goto('http://frontend.test/decision-errors.html');
      await page.locator('[data-error-summary] a[href="#id_evidence_url"]').click();
      await expect(page.locator('#id_evidence_url')).toBeFocused();
      await expect(page.locator('details.form-section')).toHaveAttribute('open');
      await page.setViewportSize({ width: 390, height: 900 });
      await page.goto('http://frontend.test/public-single.html');
      await page.locator('.preferences > summary').click();
      await expect(page.locator('.language-selector')).toBeVisible();
      await page.locator('#language-select').selectOption('en');
      const languageRequest = page.waitForRequest(request => request.method() === 'POST');
      await page.locator('.language-selector button').click();
      expect((await languageRequest).postData()).toContain('language=en');
      await page.goto('http://frontend.test/public-single.html');
      await page.locator('input[name=q]').fill('public network');
      const searchRequest = page.waitForRequest(request => new URL(request.url()).pathname === '/services/');
      await page.getByRole('search').getByRole('button').click();
      expect(new URL((await searchRequest).url()).searchParams.get('q')).toBe('public network');
      await page.goto('http://frontend.test/contracts-catalog.html');
      const next = page.locator('.ui-pagination a').last();
      const nextUrl = new URL(await next.getAttribute('href'), page.url());
      expect(nextUrl.searchParams.get('q')).toBe('network');
      expect(nextUrl.searchParams.get('page')).toBe('2');
      for (const fixture of ['detail', 'document-detail', 'planning-detail']) {
        await page.goto(`http://frontend.test/${fixture}.html`);
        for (const label of await page.locator('main .ui-button [data-action-label]').all()) {
          await expect(label).toBeVisible();
          expect((await label.boundingBox()).width).toBeGreaterThan(10);
        }
      }
      // Changing the OS preference updates the open page, including form controls.
      await page.goto('http://frontend.test/compliance-form.html');
      const field = page.locator('.form-panel .ui-input').first();
      const darkBackground = await field.evaluate(el => getComputedStyle(el).backgroundColor);
      await page.emulateMedia({ colorScheme: 'light' });
      await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
      await expect.poll(() => field.evaluate(el => getComputedStyle(el).backgroundColor)).not.toBe(darkBackground);
      await field.focus();
      await expect(field).toBeFocused();
      await page.emulateMedia({ colorScheme: 'dark', media: 'print' });
      await expect.poll(() => page.locator('body').evaluate(el => getComputedStyle(el).backgroundColor)).toBe('rgb(255, 255, 255)');
      await page.emulateMedia({ media: 'screen', colorScheme: 'dark' });
      expect(errors).toEqual([]);
      console.log(`${name}: responsive light/dark pages, system changes, accessibility and print passed`);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exit(1); });
