const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');

(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const page = await browser.newPage();
      page.setDefaultTimeout(10000);
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      let fail = false;
      let pendingSlow;
      let slowStarted;
      let lastSearch;
      await page.route('http://frontend.test/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/jsi18n/') {
          return route.fulfill({ path: '/fixtures/javascript-catalog.js', contentType: 'text/javascript' });
        }
        if (url.pathname === '/gestao/importacoes/00000000-0000-0000-0000-000000000013/') {
          return route.fulfill({ path: '/fixtures/import-ready.html' });
        }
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
        if (url.pathname === '/gestao/configuracoes/') {
          return route.fulfill({ path: '/fixtures/settings.html' });
        }
        const path = url.pathname.startsWith('/static/')
          ? `/app${url.pathname}` : `/fixtures/${url.pathname.slice(1) || 'public.html'}`;
        if (fs.existsSync(path)) return route.fulfill({ path });
        return route.fulfill({ status: 404, body: '' });
      });
      for (const width of [390, 1024, 1440, 1920]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto('http://frontend.test/project-summary-ACTIVE-manager.html');
        await page.evaluate(() => document.fonts.ready);
        const cards = page.locator('.project-overview-grid > *');
        await expect(cards).toHaveCount(4);
        const rows = await cards.evaluateAll(items => new Set(items.map(item => Math.round(item.getBoundingClientRect().y))).size);
        expect(rows, `${name}: project summary at ${width}`).toBe(width >= 1440 ? 1 : width === 1024 ? 2 : 4);
        await page.locator('.project-transition-actions').getByRole('button', { name: 'Mais ações' }).click();
        await page.getByRole('button', { name: 'Pausar projeto', exact: true }).click();
        const reason = page.getByLabel('Motivo da pausa (obrigatório)');
        await expect(reason).toBeVisible();
        await expect(reason).toHaveAttribute('required', '');
        const panel = await page.locator('.project-transitions').boundingBox();
        const field = await reason.boundingBox();
        expect(field.x + field.width).toBeLessThanOrEqual(panel.x + panel.width);
        expect(field.y + field.height).toBeLessThanOrEqual(panel.y + panel.height);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
        if (width === 390) {
          const heights = await page.locator('.project-transitions .ui-button:visible').evaluateAll(items => items.map(item => item.getBoundingClientRect().height));
          heights.forEach(height => expect(height).toBeGreaterThanOrEqual(44));
        }
      }
      for (const status of ['ACTIVE', 'PAUSED', 'PLANNED', 'COMPLETED', 'CANCELLED']) {
        for (const access of ['manager', 'readonly', 'restricted']) {
          await page.goto(`http://frontend.test/project-summary-${status}-${access}.html`);
          await expect(page.locator('.project-overview-grid > *')).toHaveCount(4);
          const actionable = access === 'manager' && !['COMPLETED', 'CANCELLED'].includes(status);
          await expect(page.locator('.project-transitions')).toHaveCount(actionable ? 1 : 0);
          if (actionable && status !== 'ACTIVE') {
            await expect(page.getByRole('button', { name: status === 'PAUSED' ? 'Retomar projeto' : 'Iniciar projeto', exact: true })).toBeVisible();
          }
        }
      }
      for (const width of [390, 768, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        let baseline;
        for (const tab of ['overview', 'trabalho', 'kanban', 'gantt', 'okrs', 'equipe', 'historico', 'gestao', 'records']) {
          await page.goto(`http://frontend.test/project-${tab}.html`);
          await page.evaluate(() => document.fonts.ready);
          const tabs = page.getByRole('navigation', { name: 'Seções do projeto' });
          const geometry = await tabs.evaluate(nav => {
            const rect = nav.getBoundingClientRect();
            return { x: rect.x, y: rect.y, width: rect.width,
              links: [...nav.querySelectorAll('a')].map(link => link.getBoundingClientRect().x + nav.scrollLeft) };
          });
          baseline ??= geometry;
          for (const key of ['x', 'y', 'width']) {
            expect(Math.abs(geometry[key] - baseline[key]), `${name}: ${tab} ${key} at ${width}`).toBeLessThan(1);
          }
          geometry.links.forEach((x, i) => expect(Math.abs(x - baseline.links[i])).toBeLessThan(1));
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
        }
      }
      // Both public and management layouts keep their alignment when scrolling becomes necessary.
      await page.setViewportSize({ width: 1920, height: 900 });
      for (const fixture of ['public', 'settings']) {
        await page.goto(`http://frontend.test/${fixture}.html`);
        const selector = fixture === 'public' ? '.public-header .page-container' : '.management-content';
        const menuSelector = fixture === 'public' ? '.public-header .ui-tab' : '.module-navigation-row a';
        const links = page.locator(menuSelector);
        const initial = await links.evaluateAll(items => items.map(item => item.getBoundingClientRect().x));
        for (let i = 0; i < await links.count(); i++) {
          await links.evaluateAll((items, index) => items.forEach((item, j) => item.classList.toggle('active', j === index)), i);
          const positions = await links.evaluateAll(items => items.map(item => item.getBoundingClientRect().x));
          positions.forEach((x, j) => expect(Math.abs(x - initial[j])).toBeLessThan(1));
        }
        const before = await page.locator(selector).boundingBox();
        await page.evaluate(() => {
          const spacer = document.createElement('div');
          spacer.style.height = '200vh';
          document.body.append(spacer);
        });
        const after = await page.locator(selector).boundingBox();
        expect(after.x).toBe(before.x);
        expect(after.width).toBe(before.width);
      }
      await page.goto('http://frontend.test/import-pending.html');
      await expect(page.getByRole('button', { name: 'Confirmar importação' })).toBeVisible({ timeout: 10000 });
      await expect(page.getByRole('heading', { name: 'Linhas do lote' })).toBeVisible();
      await expect(page.getByRole('row').filter({ hasText: 'REV-UI' })).toBeVisible();
      await page.goto('http://frontend.test/public.html');
      for (const fixture of ['workflow-short', 'workflow-long']) {
        for (const width of [320, 390, 768, 1024, 1280, 1440]) {
          await page.setViewportSize({ width, height: 900 });
          await page.goto(`http://frontend.test/${fixture}.html`);
          const edit = page.getByRole('link', { name: 'Editar', exact: true });
          await expect(edit.locator('[data-action-label]')).toHaveText('Editar');
          await expect(edit.locator('[data-action-label]')).toBeVisible();
          await expect(edit.locator('svg')).toBeVisible();
          const editBox = await edit.boundingBox();
          expect(editBox.height).toBeGreaterThanOrEqual(40);
          await edit.focus();
          await expect(edit).toBeFocused();
          await page.getByText('Enviar para revisão', { exact: true }).click();
          await page.getByLabel('Revisor responsável').selectOption('1');
          const confirm = page.getByRole('button', { name: 'Confirmar envio', exact: true });
          await confirm.click({ trial: true, timeout: 3000 });
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
            `${name}: ${fixture} overflow at ${width}`).toBe(true);
          await confirm.focus();
          await expect(confirm).toBeFocused();
          if (name === 'chromium' && width === 1280) {
            await page.screenshot({ path: `/screenshots/${fixture}-${width}.png` });
          }
        }
      }
      for (const width of [320, 390, 768, 1024, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto('http://frontend.test/help.html');
        await page.getByRole('navigation', { name: 'Índice dos fluxos' }).getByRole('link').first().click();
        const headerBottom = await page.locator('.topbar').evaluate(element => element.getBoundingClientRect().bottom);
        await expect.poll(() => page.locator('#acesso').evaluate(element => element.getBoundingClientRect().top),
          { message: `${name}: help heading hidden by the header at ${width}` }).toBeGreaterThanOrEqual(headerBottom);
      }
      await page.goto('http://frontend.test/public.html');
      for (const width of [320, 390, 768, 1024, 1279, 1280, 1440, 1535, 1536, 1920]) {
        await page.setViewportSize({ width, height: 900 });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${name}: overflow at ${width}`).toBe(true);
        if (width < 1536) {
          await page.locator('.public-navigation-toggle').click();
          await expect(page.locator('#publicNav')).toBeVisible();
          await expect(page.locator('.public-navigation-toggle')).toHaveAttribute('aria-expanded', 'true');
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          await page.locator('#publicNav a').first().focus();
          await page.keyboard.press('Escape');
          await expect(page.locator('#publicNav')).toBeHidden();
          await expect(page.locator('.public-navigation-toggle')).toBeFocused();
        } else {
          await expect(page.locator('.public-navigation-toggle')).toBeHidden();
          await expect(page.locator('#publicNav')).toBeVisible();
        }
      }
      for (const fixture of ['dashboard', 'dashboard-planning', 'settings', 'users', 'services', 'form-True', 'public', 'catalog', 'detail']) {
        for (const width of [320, 390, 768, 1024, 1440]) {
          await page.setViewportSize({ width, height: 900 });
          await page.goto(`http://frontend.test/${fixture}.html`);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
            `${name}: ${fixture} overflow at ${width}`).toBe(true);
          if (fixture === 'users' && width <= 390) {
            await page.locator('.filter-toggle').click();
            for (const label of ['Situação', 'Origem', 'Papel', 'Unidade']) {
              expect((await page.getByRole('combobox', { name: label, exact: true }).boundingBox()).width)
                .toBeGreaterThan(150);
            }
            await page.locator('.filter-toggle').press('Escape');
          }
          if (name === 'chromium' && [390, 1440].includes(width)) {
            await page.screenshot({ path: `/screenshots/${fixture}-${width}.png`, fullPage: true });
          }
        }
      }
      for (const fixture of ['services', 'users', 'tasks', 'project-workspace', 'topology-matrix', 'effective-controls', 'reports']) {
        for (const width of [320, 390, 768, 1440]) {
          await page.setViewportSize({ width, height: 900 });
          await page.goto(`http://frontend.test/${fixture}.html`);
          const toolbar = page.locator('.filter-toolbar').first();
          for (const tabs of await page.locator('.management-content .ui-tabs-line').all()) {
            expect((await tabs.boundingBox()).height).toBeLessThan(60);
            const current = tabs.locator('[aria-current="page"]');
            await expect(current).toHaveCount(1);
            await expect.poll(async () => {
              const container = await tabs.boundingBox();
              const link = await current.boundingBox();
              return link.x >= container.x - 1 && link.x + link.width <= container.x + container.width + 1;
            }).toBe(true);
            const lastTab = tabs.getByRole('link').last();
            await lastTab.focus();
            await expect(lastTab).toBeFocused();
            await expect(lastTab).toBeInViewport();
          }
          const toggle = toolbar.locator('.filter-toggle');
          const options = toolbar.locator('.filter-options-body');
          await expect(options).toBeHidden();
          if (width === 1440) expect((await toolbar.boundingBox()).height).toBeLessThan(60);
          await toggle.focus();
          await toggle.press('Enter');
          await expect(options).toBeVisible();
          const bounds = await options.boundingBox();
          expect(bounds.x).toBeGreaterThanOrEqual(0);
          expect(bounds.x + bounds.width).toBeLessThanOrEqual(width);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          const firstControl = options.locator('input, select').first();
          await firstControl.focus();
          await firstControl.press('Escape');
          await expect(options).toBeHidden();
          await expect(toggle).toBeFocused();
          await toggle.click();
          await page.locator('h1').click();
          await expect(options).toBeHidden();
          if (name === 'chromium' && [390, 1440].includes(width)) {
            await page.screenshot({ path: `/screenshots/filters-${fixture}-${width}.png` });
            await toggle.click();
            await page.screenshot({ path: `/screenshots/filters-${fixture}-${width}-open.png` });
          }
        }
      }
      await page.goto('http://frontend.test/tasks.html');
      await page.locator('#task-q').fill('Atualização');
      await page.locator('.filter-toggle').click();
      await page.getByLabel('Situação', { exact: true }).selectOption('TODO');
      await page.getByLabel('Prioridade', { exact: true }).selectOption('HIGH');
      await expect(page.locator('[data-filter-count]')).toHaveText('2');
      await page.locator('.filter-toolbar').getByRole('button', { name: 'Filtrar', exact: true }).click();
      await page.waitForURL(/tab=following/);
      const taskQuery = new URL(page.url()).searchParams;
      expect(taskQuery.get('q')).toBe('Atualização');
      expect(taskQuery.get('status')).toBe('TODO');
      expect(taskQuery.get('priority')).toBe('HIGH');
      await page.goto('http://frontend.test/project-workspace.html');
      await expect(page.getByRole('link', { name: 'Novo item do projeto', exact: true })).toBeVisible();
      await page.locator('.filter-toggle').click();
      await page.getByLabel('Prioridade', { exact: true }).selectOption('HIGH');
      await page.getByLabel('Prazo até').fill('2026-10-01');
      await page.getByLabel('Mostrar canceladas').check();
      await expect(page.locator('[data-filter-count]')).toHaveText('3');
      await page.locator('.filter-toggle').click();
      await page.getByRole('button', { name: 'Filtrar', exact: true }).click();
      await page.waitForURL(/cancelled=1/);
      const projectQuery = new URL(page.url()).searchParams;
      expect(projectQuery.get('priority')).toBe('HIGH');
      expect(projectQuery.get('due')).toBe('2026-10-01');
      expect(projectQuery.get('cancelled')).toBe('1');
      await page.goto('http://frontend.test/contract-reviews.html');
      await expect(page.locator('[data-filter-count]')).toHaveText('1');
      await page.locator('.filter-toggle').click();
      await page.getByLabel('Minha atuação').uncheck();
      await page.locator('.filter-toolbar').getByRole('button', { name: 'Filtrar', exact: true }).click();
      await page.waitForURL(/mine=0/);
      expect(new URL(page.url()).searchParams.getAll('mine')).toEqual(['0']);
      for (const width of [320, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto('http://frontend.test/pagination.html');
        const pagination = page.getByRole('navigation', { name: 'Paginação', exact: true });
        await expect(pagination.getByText('Página 2 de 3')).toBeVisible();
        await expect(pagination.getByRole('link', { name: 'Anterior' })).toHaveAttribute('href', '?q=rede&results=1');
        await expect(pagination.getByRole('link', { name: 'Próxima' })).toHaveAttribute('href', '?q=rede&results=3');
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      }
      for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto('http://frontend.test/dashboard.html');
        await expect(page.getByRole('heading', { name: 'Prioridades do escopo', exact: true })).toBeVisible();
        await expect(page.getByRole('heading', { name: 'Trabalho em andamento' })).toHaveCount(0);
        await expect(page.getByText('Minhas tarefas vencidas', { exact: true })).toHaveCount(0);
        await expect(page.getByText('Filas disponíveis', { exact: true })).toHaveCount(0);
        await expect(page.locator('.dashboard-kpi')).toHaveCount(6);
        await page.goto('http://frontend.test/dashboard-planning.html');
        await expect(page.getByRole('heading', { name: 'Planejamento de TIC e PDCA', exact: true })).toBeVisible();
        const planning = page.locator('[aria-labelledby="planning-overview-title"]');
        await expect(planning.locator('.metric-card')).toHaveCount(6);
        const prioritiesLink = planning.getByRole('link', { name: 'Autorizações pendentes', exact: true });
        await prioritiesLink.focus();
        await page.keyboard.press('Enter');
        await expect(page).toHaveURL(/#scope-priorities-title$/);
        await expect(page.locator('#scope-priorities-title')).toBeInViewport();
        await expect(page.locator('#scope-priorities-title')).toBeFocused();
        if (width === 390) await page.locator('[data-sidebar-toggle]').click();
        const navigation = page.getByRole('navigation', { name: 'Seções da gestão' });
        const governance = navigation.locator('details').filter({ has: page.locator('summary', { hasText: 'Governança' }) });
        await governance.locator('summary').focus();
        await page.keyboard.press('Enter');
        await expect(governance).toHaveAttribute('open', '');
        await expect(governance.getByRole('link')).toHaveText([
          'Documentos direcionadores', 'Planejamento de TI', 'Decisões e supervisão', 'Organização',
        ]);
        await expect(navigation.getByRole('link', { name: 'Visão da governança', exact: true })).toHaveCount(0);
        await page.keyboard.press('Tab');
        await expect(governance.getByRole('link').first()).toBeFocused();
      }
      for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 480 });
        await page.goto('http://frontend.test/settings.html');
        if (width === 390) await page.locator('[data-sidebar-toggle]').click();
        const gear = page.getByRole('link', { name: 'Configurações', exact: true });
        await expect(gear).toHaveAttribute('href', '/gestao/configuracoes/');
        await expect(gear).toHaveAttribute('aria-current', 'page');
        const before = await gear.boundingBox();
        expect(before.width).toBeGreaterThanOrEqual(44);
        expect(before.height).toBeGreaterThanOrEqual(44);
        expect(before.y + before.height).toBeLessThanOrEqual(480);
        const navigation = page.getByRole('navigation', { name: 'Seções da gestão' });
        await navigation.locator('summary').filter({ hasText: 'Gestão' }).click();
        await navigation.evaluate(element => { element.scrollTop = element.scrollHeight; });
        expect(await navigation.evaluate(element => element.scrollTop)).toBeGreaterThan(0);
        expect((await gear.boundingBox()).y).toBeCloseTo(before.y, 0);
        await gear.focus();
        await expect(gear).toBeFocused();
        await expect(page.getByRole('tooltip')).toHaveText('Configurações');
        await page.keyboard.press('Tab');
        await expect(page.getByRole('tooltip')).toBeHidden();
        if (name === 'chromium') {
          await page.screenshot({ path: `/screenshots/sidebar-${width}.png` });
        }
      }
      await page.setViewportSize({ width: 390, height: 480 });
      await page.goto('http://frontend.test/users.html');
      await page.locator('[data-sidebar-toggle]').click();
      const settingsLink = page.getByRole('link', { name: 'Configurações', exact: true });
      await expect(settingsLink).toHaveAttribute('aria-current', 'location');
      await settingsLink.focus();
      await page.keyboard.press('Enter');
      await expect(page).toHaveURL('http://frontend.test/gestao/configuracoes/');
      await expect(page.getByRole('heading', { name: 'Configurações', exact: true })).toBeVisible();
      await expect(page.locator('.sidebar')).toHaveJSProperty('inert', true);
      for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 480 });
        await page.goto('http://frontend.test/services.html');
        if (width === 390) await page.locator('[data-sidebar-toggle]').click();
        const nav = page.getByRole('navigation', { name: 'Seções da gestão' });
        const activeLink = nav.locator('a[aria-current="page"]');
        await expect(activeLink).toBeInViewport();
        const navBox = await nav.boundingBox();
        const activeBox = await activeLink.boundingBox();
        expect(activeBox.y).toBeGreaterThanOrEqual(navBox.y);
        expect(activeBox.y + activeBox.height).toBeLessThanOrEqual(navBox.y + navBox.height + 1);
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
      await expect(page.locator('.sidebar-footer a').last()).toBeFocused();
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
      const overlay = page.locator('.sidebar-overlay');
      const overlayBox = await overlay.boundingBox();
      await overlay.click({ position: { x: overlayBox.width - 10, y: 20 } });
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
      await page.goto('http://frontend.test/report-form.html');
      const columns = page.locator('#grc-report-form [name=columns]');
      const initialColumns = (await columns.inputValue()).split(',');
      const firstColumn = initialColumns[0];
      const moveDown = page.locator(`button[data-key="${firstColumn}"]`).last();
      await moveDown.focus();
      await page.keyboard.press('Enter');
      await expect(moveDown).toBeFocused();
      const reordered = [initialColumns[1], firstColumn, ...initialColumns.slice(2)];
      await expect(columns).toHaveValue(reordered.join(','));
      const columnCheckbox = page.locator(`input[data-key="${firstColumn}"]`);
      await columnCheckbox.focus();
      await page.keyboard.press('Space');
      await expect(columnCheckbox).toBeFocused();
      await expect(columnCheckbox).not.toBeChecked();
      await expect(columns).toHaveValue(initialColumns.slice(1).join(','));
      await page.keyboard.press('Space');
      await expect(columnCheckbox).toBeFocused();
      await expect(columnCheckbox).toBeChecked();
      await expect(columns).toHaveValue([...initialColumns.slice(1), firstColumn].join(','));
      await expect(page.locator('[data-field-name=unit]')).toBeHidden();
      await page.locator('[name=kind]').selectOption('PERFORMANCE');
      await expect(page.locator('[data-field-name=unit]')).toBeVisible();
      await expect(page.locator('[data-field-name=filter_status]')).toBeHidden();
      await expect(page.locator('[name=filter_status]')).toBeDisabled();
      await expect(page.locator('[name=cadence]')).toHaveValue('QUARTERLY');
      await page.locator('[name=kind]').selectOption('RISKS');
      await expect(page.locator('[data-field-name=filter_status]')).toBeVisible();
      await expect(page.locator('[name=filter_status]')).toBeEnabled();
      await expect(columns).toHaveValue(initialColumns.join(','));
      expect(errors).toEqual([]);
      console.log(`${name}: responsive navigation, focus, error links, picker selection, retry and races passed`);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exit(1); });
