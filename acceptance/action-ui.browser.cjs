const { chromium, firefox, webkit, expect } = require('@playwright/test');
(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const page = await browser.newPage();
      const errors = [];
      page.on('pageerror', error => { errors.push(error.message); console.error(error.stack); });
      await page.route('http://actions.test/**', route => {
        const path = new URL(route.request().url()).pathname;
        if (path === '/jsi18n/') return route.fulfill({ path: '/fixtures/javascript-catalog.js', contentType: 'text/javascript' });
        return route.fulfill({ path: path.startsWith('/static/') ? `/app${path}` : `/fixtures${path}` });
      });
      for (const width of [360, 720, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        for (const fixture of ['rules', 'evidence', 'notifications', 'task', 'contracts']) {
          await page.goto(`http://actions.test/${fixture}.html`);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${name}: ${fixture} at ${width}`).toBe(true);
          if (name === 'chromium') await page.screenshot({ path: `/screenshots/${fixture}-${width}.png`, fullPage: true });
        }
        await page.goto('http://actions.test/task.html');
        const more = page.getByRole('button', { name: 'Mais ações', exact: true });
        await expect(page.getByRole('button', { name: 'Concluir', exact: true })).toBeVisible();
        await more.focus();
        await page.keyboard.press('ArrowDown');
        await expect(page.getByRole('button', { name: 'Aguardar', exact: true })).toBeFocused();
        await page.keyboard.press('End');
        await expect(page.getByRole('button', { name: 'Cancelar tarefa', exact: true })).toBeFocused();
        await page.keyboard.press('Escape');
        await expect(more).toBeFocused();
        await expect(more).toHaveAttribute('aria-expanded', 'false');
        await more.click();
        await page.getByRole('button', { name: 'Bloquear', exact: true }).click();
        await expect(page.getByLabel('Impedimento', { exact: true })).toBeFocused();
        await expect(page.getByRole('region', { name: 'Bloquear' })).toBeVisible();
        expect(await page.locator('.dropdown-menu form').count()).toBe(0);
        await page.getByLabel('Impedimento', { exact: true }).fill('Dependência externa pendente');
        const blockForm = page.getByLabel('Impedimento', { exact: true }).locator('..').locator('..');
        await expect(blockForm).toHaveAttribute('method', 'post');
        await expect(blockForm.locator('[name=csrfmiddlewaretoken]')).toHaveValue('action-test-token');
        await expect(page.getByRole('button', { name: 'Confirmar bloqueio' })).toHaveAttribute('data-confirm', /Bloquear/);
        if (name === 'chromium') await page.screenshot({ path: `/screenshots/task-panel-${width}.png`, fullPage: true });
        await page.keyboard.press('Escape');
        await expect(more).toBeFocused();
        await expect(page.getByLabel('Impedimento', { exact: true })).toBeHidden();
        if (width === 360) {
          const box = await more.boundingBox(); expect(box.width).toBeGreaterThanOrEqual(44); expect(box.height).toBeGreaterThanOrEqual(44);
        }
      }
      await page.goto('http://actions.test/readonly.html');
      await expect(page.getByRole('button', { name: 'Mais ações', exact: true })).toHaveCount(0);
      await page.goto('http://actions.test/components.html');
      await expect(page.getByRole('button', { name: 'Vazio' })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Duas ações' })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Remover linha', exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Remover outra linha', exact: true })).toBeHidden();
      const rowMenu = page.getByRole('button', { name: 'Três ações', exact: true });
      await rowMenu.focus(); await page.keyboard.press('ArrowUp');
      await expect(page.getByRole('button', { name: 'Remover outra linha', exact: true })).toBeFocused();
      await page.keyboard.press('Escape');
      const menuTrigger = page.getByRole('button', { name: 'Ações da conexão' });
      await menuTrigger.click();
      const sync = page.getByRole('button', { name: 'Sincronizar agora' });
      await sync.click({ trial: true });
      const box = await sync.boundingBox();
      expect(await page.evaluate(({ x, y }) => document.elementFromPoint(x, y).textContent, { x: box.x + 10, y: box.y + box.height / 2 })).toContain('Sincronizar');
      await sync.focus(); await page.keyboard.press('Escape'); await expect(menuTrigger).toBeFocused();
      await expect(page.getByRole('link', { name: 'Anterior' })).toHaveAttribute('href', '?page=1');
      await expect(page.getByRole('link', { name: 'Próxima' })).toHaveAttribute('href', '?page=3');
      let submission;
      await page.route('**/sync/', route => {
        submission = { method: route.request().method(), body: route.request().postData() };
        return route.fulfill({ path: '/fixtures/components.html' });
      });
      await menuTrigger.click(); await sync.click();
      await expect(page).toHaveURL('http://actions.test/sync/');
      expect(submission.method).toBe('POST');
      expect(new URLSearchParams(submission.body).get('csrfmiddlewaretoken')).toBe('action-test-token');
      // HTMX initializes a fragment once, updates labels and removes live tooltip instances.
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        target.innerHTML = '<button type="button" class="btn btn-icon" title="Dinâmico" aria-label="Dinâmico">+</button>';
        document.dispatchEvent(new CustomEvent('htmx:load', { detail: { elt: target } }));
        document.dispatchEvent(new CustomEvent('htmx:load', { detail: { elt: target } }));
      });
      const dynamic = page.getByRole('button', { name: 'Dinâmico', exact: true });
      await dynamic.focus(); await expect(page.getByRole('tooltip').filter({ hasText: /^Dinâmico$/ })).toHaveCount(1);
      await page.evaluate(() => window.GovActionUI.updateLabel(document.querySelector('#dynamic button'), 'Atualizado'));
      await expect(page.getByRole('tooltip').filter({ hasText: /^Atualizado$/ })).toHaveCount(1);
      await page.keyboard.press('Escape'); await expect(page.locator('.tooltip.show')).toHaveCount(0);
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        document.dispatchEvent(new CustomEvent('htmx:beforeCleanupElement', { detail: { elt: target } })); target.remove();
      });
      await expect(page.getByRole('tooltip')).toHaveCount(0);
      // A modal's top layer must contain its menu and tooltips as well.
      await page.evaluate(() => {
        const dialog = document.createElement('dialog');
        dialog.innerHTML = '<div data-action-menu="Ações no diálogo"><a href="/task.html">Abrir tarefa</a></div>';
        document.body.append(dialog); dialog.showModal(); window.GovActionUI.initialize(dialog);
      });
      await page.getByRole('button', { name: 'Ações no diálogo' }).click();
      await page.getByRole('link', { name: 'Abrir tarefa' }).click({ trial: true });
      await page.getByRole('link', { name: 'Abrir tarefa' }).focus(); await page.keyboard.press('Escape');
      await expect(page.getByRole('button', { name: 'Ações no diálogo' })).toBeFocused();
      expect(errors).toEqual([]);
      console.log(`${name}: compact actions passed`);
    } finally { await browser.close(); }
  }
})().catch(error => { console.error(error); process.exit(1); });
