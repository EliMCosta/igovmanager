const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('node:fs');
(async () => {
  const matrix = [];
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const context = await browser.newContext({locale: "en-US"});
      const page = await context.newPage();
      const errors = [];
      let catalog = 'javascript-catalog.js';
      page.on('pageerror', error => { errors.push(error.message); console.error(error.stack); });
      await page.route('http://actions.test/**', route => {
        const path = new URL(route.request().url()).pathname;
        if (path === '/jsi18n/') return route.fulfill({ path: `/fixtures/${catalog}`, contentType: 'text/javascript' });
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
        const more = page.getByRole('button', { name: 'More actions', exact: true });
        await expect(page.locator('#task-next-action summary').filter({ hasText: 'Complete task' })).toBeVisible();
        for (const activate of [() => more.click(), () => more.press('Space'), () => more.press('Enter')]) {
          await activate();
          await expect(more).toHaveAttribute('aria-expanded', 'true');
          await expect(page.locator('.action-menu-popup:popover-open')).toHaveCount(1);
          await activate();
          await expect(more).toHaveAttribute('aria-expanded', 'false');
          await expect(page.locator('.action-menu-popup:popover-open')).toHaveCount(0);
        }
        await more.click();
        await page.getByRole('heading', { level: 1 }).click();
        await expect(more).toHaveAttribute('aria-expanded', 'false');
        await expect(page.locator('.action-menu-popup:popover-open')).toHaveCount(0);
        await more.focus();
        await page.keyboard.press('ArrowDown');
        await expect(page.getByRole('button', { name: 'Wait', exact: true })).toBeFocused();
        if (name === 'chromium') {
          const scan = await new AxeBuilder({ page }).include('.action-menu-popup:popover-open').withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
          expect(scan.violations).toEqual([]);
        }
        await page.keyboard.press('End');
        await expect(page.getByRole('button', { name: 'Cancel task', exact: true })).toBeFocused();
        await page.keyboard.press('Escape');
        await expect(more).toBeFocused();
        await expect(more).toHaveAttribute('aria-expanded', 'false');
        await more.click();
        await page.getByRole('button', { name: 'Block', exact: true }).click();
        await expect(page.getByLabel('Blocker', { exact: true })).toBeFocused();
        await expect(page.getByRole('region', { name: 'Block' })).toBeVisible();
        expect(await page.locator('.ui-menu-popup:popover-open form').count()).toBe(0);
        await page.getByLabel('Blocker', { exact: true }).fill('Pending external dependency');
        const blockForm = page.getByLabel('Blocker', { exact: true }).locator('..').locator('..');
        await expect(blockForm).toHaveAttribute('method', 'post');
        await expect(blockForm.locator('[name=csrfmiddlewaretoken]')).toHaveValue('action-test-token');
        await expect(page.getByRole('button', { name: 'Confirm block' })).toHaveAttribute('data-confirm', /Block/);
        if (name === 'chromium') await page.screenshot({ path: `/screenshots/task-panel-${width}.png`, fullPage: true });
        await page.keyboard.press('Escape');
        await expect(more).toBeFocused();
        await expect(page.getByLabel('Blocker', { exact: true })).toBeHidden();
        if (width === 360) {
          const box = await more.boundingBox(); expect(box.width).toBeGreaterThanOrEqual(44); expect(box.height).toBeGreaterThanOrEqual(44);
        }
      }
      await page.goto('http://actions.test/readonly.html');
      await expect(page.getByRole('button', { name: 'More actions', exact: true })).toHaveCount(0);
      await page.goto('http://actions.test/components.html');
      await expect(page.getByRole('button', { name: 'Empty' })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Two actions' })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Remove row', exact: true })).toBeHidden();
      await expect(page.getByRole('button', { name: 'Remove another row', exact: true })).toBeHidden();
      const rowMenu = page.getByRole('button', { name: 'Three actions', exact: true });
      await rowMenu.focus(); await page.keyboard.press('ArrowUp');
      await expect(page.getByRole('button', { name: 'Remove another row', exact: true })).toBeFocused();
      await page.keyboard.press('Escape');
      const menuTrigger = page.getByRole('button', { name: 'Connection actions' });
      await menuTrigger.click();
      const sync = page.getByRole('button', { name: 'Sync now' });
      await sync.click({ trial: true });
      const box = await sync.boundingBox();
      expect(await page.evaluate(({ x, y }) => document.elementFromPoint(x, y).textContent, { x: box.x + 10, y: box.y + box.height / 2 })).toContain('Sync');
      await sync.focus(); await page.keyboard.press('Escape'); await expect(menuTrigger).toBeFocused();
      await expect(page.getByRole('link', { name: 'Prev' })).toHaveAttribute('href', '?page=1');
      await expect(page.getByRole('link', { name: 'Next' })).toHaveAttribute('href', '?page=3');
      let submission;
      await page.route('**/sync/', route => {
        submission = { method: route.request().method(), body: route.request().postData() };
        return route.fulfill({ path: '/fixtures/components.html' });
      });
      await menuTrigger.click(); await sync.click();
      await expect(page).toHaveURL('http://actions.test/sync/');
      await page.waitForLoadState('load');
      await expect(page.locator('#dynamic')).toBeAttached();
      expect(submission.method).toBe('POST');
      expect(new URLSearchParams(submission.body).get('csrfmiddlewaretoken')).toBe('action-test-token');
      // HTMX initializes a fragment once, updates labels and removes live tooltip instances.
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        target.innerHTML = '<button type="button" class="ui-button ui-button-icon" title="Dynamic" aria-label="Dynamic">+</button>';
        document.dispatchEvent(new CustomEvent('htmx:load', { detail: { elt: target } }));
        document.dispatchEvent(new CustomEvent('htmx:load', { detail: { elt: target } }));
      });
      const dynamic = page.locator('#dynamic button');
      await dynamic.focus(); await expect(page.locator('.ui-tooltip:popover-open').filter({ hasText: /^Dynamic$/ })).toHaveCount(1);
      await expect(dynamic).not.toHaveAttribute('aria-describedby');
      await expect(page.locator('.ui-tooltip:popover-open')).toHaveAttribute('aria-hidden', 'true');
      await page.evaluate(() => window.GovActionUI.updateLabel(document.querySelector('#dynamic button'), 'Updated'));
      await expect(page.locator('.ui-tooltip:popover-open').filter({ hasText: /^Updated$/ })).toHaveCount(1);
      await page.keyboard.press('Escape'); await expect(page.locator('.ui-tooltip:popover-open')).toHaveCount(0);
      await dynamic.evaluate(button => {
        button.classList.add('ui-button-success');
        button.setAttribute('aria-pressed', 'true');
        window.GovActionUI.setIcon(button, 'download', 'Download updated evidence');
      });
      await expect(dynamic).toHaveClass(/ui-button-icon/);
      await expect(dynamic).toHaveClass(/ui-button-success/);
      await expect(dynamic).toHaveAttribute('aria-pressed', 'true');
      await expect(dynamic).toHaveAccessibleName('Download updated evidence');
      await dynamic.evaluate(button => { button.disabled = true; window.GovActionUI.setIcon(button, 'copy', 'Copy evidence'); });
      await expect(dynamic).toBeDisabled();
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        target.insertAdjacentHTML('beforeend', '<span id="existing-description">Existing detail</span><summary tabindex="0" data-ui-tooltip title="Additional help" aria-describedby="existing-description">Information</summary>');
        window.GovActionUI.initialize(target);
      });
      const help = page.locator('#dynamic summary');
      await help.focus();
      await expect(help).toHaveAccessibleDescription('Existing detail Additional help');
      await help.blur();
      await expect(help).toHaveAttribute('aria-describedby', 'existing-description');
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        target.insertAdjacentHTML('beforeend', '<button type="button" class="ui-button ui-button-icon" aria-label="Edit" title="Requires management access">Edit</button>');
        window.GovActionUI.initialize(target);
      });
      const described = page.getByRole('button', { name: 'Edit', exact: true });
      await described.focus();
      await expect(described).toHaveAccessibleDescription('Requires management access');
      await expect(page.getByRole('tooltip')).toHaveText('Requires management access');
      const detachedTouches = await page.evaluate(() => {
        const dialog = document.createElement('dialog');
        const button = document.createElement('button'); dialog.append(button); document.body.append(dialog);
        window.GovActionUI.setIcon(button, 'close', 'Close');
        window.GovActionUI.dispose(dialog); dialog.remove();
        let calls = 0; const removeAttribute = button.removeAttribute.bind(button);
        button.removeAttribute = name => { calls++; removeAttribute(name); };
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        return calls;
      });
      expect(detachedTouches).toBe(0);
      await page.evaluate(() => {
        const target = document.querySelector('#dynamic');
        document.dispatchEvent(new CustomEvent('htmx:beforeCleanupElement', { detail: { elt: target } })); target.remove();
      });
      await expect(page.getByRole('tooltip')).toHaveCount(0);
      // A modal's top layer must contain its menu and tooltips as well.
      await page.evaluate(() => {
        const dialog = document.createElement('dialog');
        dialog.setAttribute('aria-label', 'Test dialog');
        dialog.innerHTML = '<div data-action-menu="Dialog actions"><a href="/task.html">Open dialog task</a></div>';
        document.body.append(dialog); dialog.showModal(); window.GovActionUI.initialize(dialog);
      });
      await page.getByRole('button', { name: 'Dialog actions' }).click();
      await page.getByRole('link', { name: 'Open dialog task' }).click({ trial: true });
      if (name === 'chromium') {
        const scan = await new AxeBuilder({ page }).include('dialog').withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
        expect(scan.violations).toEqual([]);
      }
      await page.getByRole('link', { name: 'Open dialog task' }).focus(); await page.keyboard.press('Escape');
      await expect(page.getByRole('button', { name: 'Dialog actions' })).toBeFocused();
      for (const language of ['en', 'pt-br', 'es']) {
        catalog = `${language}-catalog.js`;
        for (const width of [360, 768, 1440]) {
          await page.setViewportSize({ width, height: 1000 });
          for (const theme of ['light', 'dark']) {
            for (const density of ['comfortable', 'compact']) {
              await page.goto(`http://actions.test/${language}-showcase.html`);
              await page.evaluate(({ theme, density }) => {
                document.documentElement.dataset.theme = theme;
                document.documentElement.dataset.density = density;
              }, { theme, density });
              await page.evaluate(() => document.fonts.ready);
              await page.locator('#tones').evaluate(element => Promise.all(element.getAnimations({ subtree: true }).map(animation => animation.finished)));
              expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${name}/${language}/${width}/${theme}/${density}`).toBe(true);
              const header = page.locator('#overflow-header');
              await expect(header.locator(':scope > form[action="/approve/"]')).toBeVisible();
              await expect(header.locator(':scope > .action-menu')).toHaveCount(1);
              await expect(header.locator(':scope > .ui-button, :scope > form')).toHaveCount(3);
              const opener = header.locator('.action-menu > button');
              await opener.focus(); await opener.press('ArrowDown');
              const popup = header.locator('.action-menu-popup');
              await expect(popup.locator('a[href="/download/"]')).toBeFocused();
              await expect(popup.locator('hr')).toHaveCount(1);
              await expect(popup.locator('form:last-child')).toHaveAttribute('action', '/remove/');
              await expect(popup.locator('form:last-child button [data-action-label]')).toHaveCSS('position', 'static');
              await page.keyboard.press('Escape'); await expect(opener).toBeFocused();
              const geometry = await page.locator('#overflow-row > a').evaluateAll(items => items.map(item => ({
                width: item.getBoundingClientRect().width, height: item.getBoundingClientRect().height,
                label: getComputedStyle(item.querySelector('[data-action-label]')).position,
              })));
              for (const box of geometry) {
                expect(box.width).toBeGreaterThanOrEqual(width === 360 ? 44 : 40);
                expect(box.height).toBeGreaterThanOrEqual(width === 360 ? 44 : 40);
                expect(box.label).toBe(width === 360 ? 'static' : 'absolute');
              }
              const contrasts = await page.locator('#tones button').evaluateAll(items => {
                const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
                const ctx = canvas.getContext('2d');
                const luminance = color => {
                  ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1);
                  const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map(v => { v /= 255; return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
                  return rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722;
                };
                return items.map(item => {
                  let parent = item;
                  while (getComputedStyle(parent).backgroundColor === 'rgba(0, 0, 0, 0)' && parent.parentElement) parent = parent.parentElement;
                  const values = [luminance(getComputedStyle(item).color), luminance(getComputedStyle(parent).backgroundColor)].sort((a, b) => a - b);
                  return (values[1] + .05) / (values[0] + .05);
                });
              });
              for (const ratio of contrasts) expect(ratio).toBeGreaterThanOrEqual(4.5);
              if (width === 360 && density === 'compact') {
                const scan = await new AxeBuilder({ page }).include('.management-content').withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
                expect(scan.violations).toEqual([]);
                await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
                expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
                await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
              }
              if (name === 'chromium' && density === 'compact') await page.screenshot({ path: `/screenshots/actions-${language}-${width}-${theme}.png`, fullPage: true });
              matrix.push({ browser: name, language, width, theme, density, contrasts });
            }
          }
        }
      }
      catalog = 'javascript-catalog.js';
      await page.goto('http://actions.test/showcase.html');
      const menuRemove = page.locator('#overflow-header form[action="/remove/"] button');
      await page.locator('#overflow-header .action-menu > button').click();
      await page.evaluate(() => {
        const button = document.querySelector('#overflow-header form[action="/remove/"] button');
        window.addEventListener('submit', event => event.preventDefault(), { once: true });
        button.form.requestSubmit(button);
      });
      await expect(menuRemove).toHaveClass(/is-loading/);
      await expect(menuRemove).toHaveAttribute('aria-busy', 'true');
      await expect(menuRemove).toHaveAccessibleName('Remove', { timeout: 5000 });
      await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })));
      await expect(menuRemove).not.toHaveClass(/is-loading/);
      await expect(menuRemove).not.toHaveAttribute('aria-busy');
      const saving = page.locator('#tones .ui-button-primary');
      await saving.evaluate(button => { button.classList.add('is-loading'); button.setAttribute('aria-busy', 'true'); });
      await expect(saving).toHaveAccessibleName('Save');
      await expect(saving).toHaveAttribute('aria-busy', 'true');
      await page.goto('http://actions.test/task-full.html');
      const checklist = page.locator('#task-checklist li').first();
      await expect(checklist.locator('form[action$="/toggle/"] button')).toHaveAccessibleName(/Mark done\s*: Check the institutional/);
      const checklistMore = checklist.locator('details.workflow-action').first();
      await expect(checklistMore.locator(':scope > summary')).toHaveAccessibleName(/More actions:\s*Check the institutional/);
      await checklistMore.locator(':scope > summary').click();
      await expect(checklistMore.locator('.workflow-popover details.workflow-action > summary').first()).toHaveAccessibleName(/Edit\s*: Check the institutional/);
      await expect(checklistMore.locator('.workflow-popover > form:last-child')).toHaveAttribute('action', /checklist.*remove/);
      await expect(checklistMore.locator('.workflow-popover > form:last-child button')).toHaveAccessibleName(/Remove\s*: Check the institutional/);
      await page.screenshot({ path: `/screenshots/task-full-${name}.png`, fullPage: true });
      await page.goto('http://actions.test/gantt-blocked.html');
      const blocked = page.locator('[data-gantt-edit]');
      await expect(blocked).toBeDisabled();
      await expect(blocked).toHaveAccessibleDescription('Management access is required.');
      await expect(page.getByText('Management access is required.')).toBeVisible();
      // The real Gantt panel must dispose its dynamically created tooltip before removal.
      await page.addScriptTag({ path: '/app/static/js/gantt-editor.js' });
      await page.locator('[data-gantt-more] .action-menu > button').click();
      await page.locator('[data-gantt-help]').click();
      await page.locator('.gantt-editor-dialog button').evaluate(button => {
        window.detachedGanttTouches = 0;
        const remove = button.removeAttribute.bind(button);
        button.removeAttribute = name => { window.detachedGanttTouches++; remove(name); };
      });
      await page.locator('.gantt-editor-dialog button').click();
      await page.evaluate(() => { window.detachedGanttTouches = 0; });
      await page.keyboard.press('Escape');
      expect(await page.evaluate(() => window.detachedGanttTouches)).toBe(0);
      await page.goto('http://actions.test/gantt-editable.html');
      await page.addScriptTag({ path: '/app/static/js/gantt-row-window.js' });
      await page.addScriptTag({ path: '/app/static/js/gantt-editor.js' });
      await page.locator('[data-gantt-start]').evaluate(button => {
        window.oldGanttTouches = 0;
        const remove = button.removeAttribute.bind(button);
        button.removeAttribute = name => { window.oldGanttTouches++; remove(name); };
      });
      await page.locator('[data-gantt-edit]').click();
      await page.evaluate(() => { window.oldGanttTouches = 0; });
      await page.keyboard.press('Escape');
      expect(await page.evaluate(() => window.oldGanttTouches)).toBe(0);
      await page.locator('[data-gantt-more] .action-menu > button').click();
      await page.locator('[data-gantt-start]').focus();
      await expect(page.locator('.ui-tooltip:popover-open')).toHaveText('Start');
      for (const options of [{ hasTouch: true }, { javaScriptEnabled: false }]) {
        const alternative = await browser.newContext({ ...options, viewport: { width: 1440, height: 1000 } });
        const other = await alternative.newPage();
        await other.route('http://actions.test/**', route => {
          const path = new URL(route.request().url()).pathname;
          return route.fulfill({ path: path === '/jsi18n/' ? '/fixtures/javascript-catalog.js' : path.startsWith('/static/') ? `/app${path}` : `/fixtures${path}` });
        });
        await other.goto('http://actions.test/showcase.html');
        if (options.hasTouch) {
          expect(await other.evaluate(() => matchMedia('(pointer: coarse)').matches)).toBe(true);
          await expect(other.locator('#overflow-row > a').first().locator('[data-action-label]')).toHaveCSS('position', 'static');
          const box = await other.locator('#overflow-row > a').first().boundingBox();
          expect(box.height).toBeGreaterThanOrEqual(44);
        } else {
          await expect(other.locator('#overflow-header > form[action="/approve/"] button')).toHaveAccessibleName('Approve');
          await expect(other.locator('#overflow-header > form[action="/remove/"] button')).toHaveAccessibleName('Remove');
          await expect(other.locator('#overflow-header > a[href="/download/"]')).toBeVisible();
          await other.goto('http://actions.test/planning-downloads.html');
          for (const label of ['Needs inventory (XLSX)', 'Goals and actions plan (XLSX)', 'Risk plan (XLSX)']) {
            const link = other.getByRole('link', { name: label });
            await expect(link).toBeVisible();
            await expect(link.locator('[data-action-label]')).toHaveCSS('position', 'static');
          }
        }
        await alternative.close();
      }
      expect(errors).toEqual([]);
      console.log(`${name}: compact actions passed`);
    } finally { await browser.close(); }
  }
  fs.writeFileSync('/screenshots/matrix.json', JSON.stringify(matrix, null, 2));
})().catch(error => { console.error(error); process.exit(1); });
