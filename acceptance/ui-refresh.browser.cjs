const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');

// Rendered Django fixtures exercise both themes without changing application data.
(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const page = await browser.newPage({ locale: 'pt-BR' });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route('http://frontend.test/**', route => {
        const pathname = new URL(route.request().url()).pathname;
        const path = pathname === '/jsi18n/' ? '/fixtures/javascript-catalog.js'
          : pathname.startsWith('/static/') ? `/app${pathname}` : `/fixtures/${pathname.slice(1)}`;
        return fs.existsSync(path) ? route.fulfill({ path, ...(pathname === '/jsi18n/' ? { contentType: 'text/javascript' } : {}) })
          : route.fulfill({ status: 404, body: '' });
      });
      const fixtures = ['public', 'public-populated', 'catalog', 'catalog-empty', 'detail', 'login', 'dashboard', 'dashboard-planning', 'compliance-form', 'project-workspace', 'project-kanban', 'project-gantt', 'settings'];
      for (const theme of ['light', 'dark']) {
        await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
        for (const fixture of fixtures) {
          for (const width of [320, 390, 768, 1024, 1440]) {
            await page.setViewportSize({ width, height: 900 });
            await page.goto(`http://frontend.test/${fixture}.html`);
            await page.evaluate(() => document.fonts.ready);
            await expect(page.locator('html')).toHaveAttribute('data-bs-theme', theme);
            expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
              `${name}: ${fixture} ${theme} overflow at ${width}`).toBe(true);
            if (fixture.startsWith('public')) {
              const hero = page.locator('.hero-image');
              await expect(hero).toHaveJSProperty('complete', true);
              expect(await hero.evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
              if (width >= 1024) {
                const cta = await page.locator('.hero-actions .btn').boundingBox();
                expect(cta.y + cta.height).toBeLessThan(900);
              }
            }
            if (name === 'chromium' && [390, 1440].includes(width)) {
              await page.screenshot({ path: `/screenshots/refresh-${fixture}-${theme}-${width}.png`, fullPage: true });
            }
          }
        }
      }
      // Changing the OS preference updates the open page, including Bootstrap controls.
      await page.goto('http://frontend.test/compliance-form.html');
      const field = page.locator('.form-control').first();
      const darkBackground = await field.evaluate(el => getComputedStyle(el).backgroundColor);
      await page.emulateMedia({ colorScheme: 'light' });
      await expect(page.locator('html')).toHaveAttribute('data-bs-theme', 'light');
      expect(await field.evaluate(el => getComputedStyle(el).backgroundColor)).not.toBe(darkBackground);
      await field.focus();
      await expect(field).toBeFocused();
      await page.emulateMedia({ colorScheme: 'dark', media: 'print' });
      await expect.poll(() => page.locator('body').evaluate(el => getComputedStyle(el).backgroundColor)).toBe('rgb(244, 247, 246)');
      await page.emulateMedia({ media: 'screen', colorScheme: 'dark' });
      expect(errors).toEqual([]);
      console.log(`${name}: responsive light/dark pages, system changes, images and print passed`);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exit(1); });
