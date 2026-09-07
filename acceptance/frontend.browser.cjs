const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');

(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const page = await browser.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      let fail = false;
      let pendingSlow;
      let slowStarted;
      let lastSearch;
      await page.route('http://frontend.test/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/search/') {
          lastSearch = url;
          if (url.searchParams.get('q') === 'slow') {
            slowStarted?.();
            await new Promise(resolve => { pendingSlow = resolve; });
          }
          if (fail) return route.abort();
          const number = url.searchParams.get('page') === '2' || url.searchParams.get('q') === 'fast' ? 2 : 1;
          return route.fulfill({ contentType: 'text/html', body: fs.readFileSync(`/fixtures/results-${number}.html`, 'utf8') });
        }
        const path = url.pathname.startsWith('/static/')
          ? `/app${url.pathname}` : `/fixtures/${url.pathname.slice(1) || 'public.html'}`;
        if (fs.existsSync(path)) return route.fulfill({ path });
        return route.fulfill({ status: 404, body: '' });
      });
      await page.goto('http://frontend.test/public.html');
      for (const width of [320, 390, 768, 991, 992, 1024, 1199, 1200, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${name}: overflow at ${width}`).toBe(true);
        if (width < 1200) {
          await page.locator('.navbar-toggler').click();
          await expect(page.locator('#publicNav')).toHaveClass(/collapse show/);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          await page.locator('.navbar-toggler').click();
          await expect(page.locator('#publicNav')).toBeHidden();
        }
      }
      await page.setViewportSize({ width: 390, height: 900 });
      await page.goto('http://frontend.test/form-True.html');
      const sidebar = page.locator('.sidebar');
      const toggle = page.locator('[data-sidebar-toggle]');
      await expect(sidebar).toHaveJSProperty('inert', true);
      await toggle.focus();
      await page.keyboard.press('Shift+Tab');
      expect(await page.evaluate(() => !!document.activeElement.closest('.sidebar'))).toBe(false);
      await toggle.focus();
      await page.keyboard.press('Enter');
      await expect(sidebar).toBeFocused();
      await expect(page.locator('.management-main')).toHaveJSProperty('inert', true);
      await page.keyboard.press('Shift+Tab');
      await expect(page.locator('.sidebar-footer a')).toBeFocused();
      await page.keyboard.press('Tab');
      await expect(page.locator('.sidebar-brand')).toBeFocused();
      await page.keyboard.press('Escape');
      await expect(toggle).toBeFocused();
      await expect(sidebar).toHaveJSProperty('inert', true);
      await toggle.click();
      await page.setViewportSize({ width: 1440, height: 900 });
      await expect(sidebar).not.toHaveAttribute('aria-modal');
      await expect(sidebar).toHaveJSProperty('inert', false);
      await expect(page.locator('.management-main')).toHaveJSProperty('inert', false);
      await page.setViewportSize({ width: 390, height: 900 });
      await expect(toggle).toBeFocused();
      await toggle.click();
      await page.locator('.sidebar-overlay').click({ position: { x: 380, y: 20 } });
      await expect(toggle).toBeFocused();
      await page.locator('[data-error-summary] a[href="#id_groups_group"]').click();
      await expect(page.locator('#id_groups_0')).toBeFocused();
      await expect(page.locator('details.form-section')).toHaveAttribute('open');
      await page.locator('[data-error-summary] a[href="#id_control"]').click();
      await expect(page.locator('[data-control-query]')).toBeFocused();

      console.log(`${name}: navigation passed`);
      for (const multiple of [true, false]) {
        console.log(`${name}: picker multiple=${multiple}`);
        await page.goto(`http://frontend.test/form-${multiple ? 'True' : 'False'}.html`);
        const query = page.locator('[data-control-query]');
        const results = page.locator('[data-control-results]');
        const option1 = page.locator('[data-control-option][data-control-id="1"]');
        const option2 = page.locator('[data-control-option][data-control-id="2"]');
        const resetDirty = () => page.locator('form[data-track-unsaved]').evaluate(form => { delete form.dataset.dirty; });
        const values = () => page.locator('form[data-track-unsaved]').evaluate(form => new FormData(form).getAll('control'));
        await query.fill('find');
        await expect(option1).toBeEnabled();
        await resetDirty();
        await option1.click();
        await expect(page.locator('form[data-track-unsaved]')).toHaveAttribute('data-dirty', 'true');
        expect(await values()).toEqual(['1']);
        const warning = page.waitForEvent('dialog', { timeout: 5000 });
        const navigation = page.getByRole('link', { name: 'Cancelar', exact: true }).click({ noWaitAfter: true });
        const dialog = await warning;
        expect(dialog.type()).toBe('beforeunload');
        await dialog.dismiss();
        await navigation;
        await expect(page).toHaveURL(/form-(True|False)\.html$/);
        await page.getByRole('button', { name: 'Próxima', exact: true }).click();
        await expect(option2).toBeEnabled();
        await option2.click();
        expect(await values()).toEqual(multiple ? ['1', '2'] : ['2']);
        await resetDirty();
        await page.locator('[data-control-remove]').last().click();
        expect(await values()).toEqual(multiple ? ['1'] : []);
        await expect(page.locator('form[data-track-unsaved]')).toHaveAttribute('data-dirty', 'true');
        expect(await page.evaluate(() => document.activeElement.matches('[data-control-remove], [data-control-query]'))).toBe(true);

        // A failed request keeps selections and provides an actionable retry.
        fail = true;
        await query.fill('failure');
        await expect(page.locator('[data-control-retry]')).toBeVisible();
        expect(await values()).toEqual(multiple ? ['1'] : []);
        await expect(results).toHaveAttribute('aria-busy', 'false');
        fail = false;
        await page.locator('[data-control-retry]').click();
        await expect(page.locator('[data-control-retry]')).toBeHidden();
        await expect(results).toHaveJSProperty('inert', false);
        await expect(option1).toHaveJSProperty('disabled', multiple);

        // Release an obsolete response only after the newer response is displayed.
        const started = new Promise(resolve => { slowStarted = resolve; });
        await query.fill('slow');
        await Promise.race([started, new Promise((_, reject) => setTimeout(() => reject(new Error("Slow search did not start")), 5000))]);
        await expect(results).toHaveAttribute('aria-busy', 'true');
        await query.fill('fast');
        await expect(option2).toBeVisible();
        pendingSlow();
        await expect(option1).toHaveCount(0);
        await page.locator('#catalog').selectOption('new');
        await expect(query).toHaveValue('');
        await expect(option1).toBeEnabled();
        expect(lastSearch.searchParams.get('catalog_release')).toBe('new');
        expect(lastSearch.searchParams.has('control')).toBe(false);
        expect(await values()).toEqual([]);
        await page.locator('form[data-track-unsaved]').evaluate(form => { form.dataset.submitted = 'true'; });
      }
      expect(errors).toEqual([]);
      console.log(`${name}: responsive navigation, focus, error links, picker selection, retry and races passed`);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exit(1); });
