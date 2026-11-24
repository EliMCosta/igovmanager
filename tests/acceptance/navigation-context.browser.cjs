const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { checkPageHelp } = require('./interface-clarity.browser.cjs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
let lastPage;
// Links and redirects carry the analysis scope (scope_unit/scope_mode/scope_content); compare without it.
const unscoped = href => {
  const url = new URL(href, 'http://x');
  for (const key of ['scope_unit', 'scope_mode', 'scope_content']) url.searchParams.delete(key);
  return url.pathname + url.search;
};

(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    for (const width of [390, 1440]) {
      const context = await browser.newContext({ viewport: { width, height: 1000 }, locale: 'en-US' });
      await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
      const page = await context.newPage();
      lastPage = page;
      const errors = [];
      page.on('pageerror', error => errors.push({ message: error.message, path: new URL(page.url()).pathname }));
      page.on('dialog', dialog => dialog.accept());
      await page.route('**/static/**', route => {
        const path = '/app' + new URL(route.request().url()).pathname;
        return fs.existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404, body: '' });
      });
      const visit = async path => {
        const response = await page.goto(data.base + path);
        expect(response.status(), path).toBe(200);
      };
      const keyboard = async locator => {
        await locator.focus();
        await expect(locator).toBeFocused();
        await page.keyboard.press('Enter');
      };
      const save = async () => {
        await Promise.all([
          page.waitForEvent('framenavigated', frame => frame === page.mainFrame()),
          keyboard(page.getByRole('button', { name: 'Save', exact: true })),
        ]);
        await page.waitForLoadState('domcontentloaded');
      };
      const selected = async label => {
        const mobile = page.locator('.module-navigation-mobile');
        if (width < 600 && !await mobile.getAttribute('open')) {
          // An open details element has an empty attribute value; inspect its property.
          if (!await mobile.evaluate(node => node.open)) await keyboard(mobile.locator('summary'));
        }
        const nav = page.locator(width < 600 ? '.module-navigation-mobile nav' : '.module-navigation-desktop nav').first();
        await expect(nav.locator('[aria-current="page"]')).toHaveText(label);
      };
      for (const [index, list] of data.lists.entries()) {
        await visit(list);
        if (index === 0) await checkPageHelp(page);
        // Collections redirect to an explicit analysis scope; compare against the scoped URL.
        const scoped = new URL(page.url());
        const listURL = scoped.pathname + scoped.search;
        await expect(page.locator('.page-header-eyebrow')).toHaveText('Management');
        // The empty state repeats the header action; use the header one.
        const newCycle = page.locator('.page-header-actions').getByRole('link', { name: 'New cycle', exact: true });
        const create = new URL(await newCycle.getAttribute('href'), data.base).href;
        await keyboard(newCycle);
        await expect(page).toHaveURL(create);
        await keyboard(page.getByRole('link', { name: 'Cancel', exact: true }));
        await expect(page).toHaveURL(data.base + listURL);
        await page.goto(create);
        await save();
        await expect(page).toHaveURL(create);
        await expect(page.locator('.form-actions-sticky').getByRole('link', { name: 'Cancel', exact: true })).toHaveAttribute('href', listURL);
        for (const [field, value] of Object.entries({ ...data.createData, code: `NAV-${name}-${width}-${index}` })) {
          const controls = page.locator(`[name="${field}"]`);
          const control = controls.first();
          if (!await controls.count()) continue;
          if (!await control.isVisible()) {
            const section = await control.evaluate(node => node.closest('.form-section')?.getAttribute('aria-labelledby'));
            if (section) await keyboard(page.locator(`.form-section-nav a[href="#${section}"]`));
          }
          const tag = await control.evaluate(node => node.tagName);
          const type = await control.getAttribute('type');
          if (tag === 'SELECT') await control.selectOption(Array.isArray(value) ? value : String(value ?? ''));
          else if (type === 'checkbox') {
            for (const checkbox of await controls.all()) {
              await checkbox.setChecked(Array.isArray(value) ? value.includes(await checkbox.getAttribute('value')) : Boolean(value));
            }
          }
          else await control.fill(String(value ?? ''));
        }
        await save();
        // Institutional cycles start without tactical plans, so a new cycle opens its strategic plan.
        await expect(page).toHaveURL(/\/management\/strategy\/plans\//);
        await selected('Cycles');
      }
      for (const form of data.forms) {
        await visit(form.path);
        const cancel = page.getByRole('link', { name: 'Cancel', exact: true });
        expect(unscoped(await cancel.getAttribute('href'))).toBe(form.destination);
        await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}), keyboard(cancel)]);
        await expect(page).toHaveURL(url => unscoped(url.href) === form.destination);
        await visit(form.path);
        await save();
        await expect(page).toHaveURL(url => unscoped(url.href) === form.destination);
        await selected('Cycles');
      }
      // A long user record stays readable on small screens; sorting retains the query and scope.
      for (const directoryWidth of (width === 390 ? [320, 390] : [1440])) {
        await page.setViewportSize({width: directoryWidth, height: 1000});
        await visit(data.userDirectory);
        const row = page.locator('main tbody tr').filter({has: page.getByRole('link', {name:data.directoryUser, exact:true})});
        await expect(row).toHaveCount(1);
        const record = row.getByRole('link', {name:data.directoryUser, exact:true});
        await expect(record).toBeVisible();
        for (const label of ['Home unit', 'Origin', 'Roles', 'Status']) {
          await expect(row.locator(`[data-label="${label}"]`)).toBeVisible();
        }
        if (directoryWidth < 600) {
          const boxes = [await row.boundingBox(), await record.boundingBox()];
          expect(boxes[1].y - boxes[0].y).toBeLessThan(45);
        }
        const sort = page.locator('main thead').getByRole('link', {name:'User', exact:true});
        await expect(sort).toBeVisible();
        const destination = new URL(await sort.getAttribute('href'), data.base);
        expect(destination.searchParams.get('q')).toBe('Responsive Directory');
        expect(destination.searchParams.get('scope_unit')).toBe('all');
        expect(destination.searchParams.has('page')).toBe(false);
        await Promise.all([page.waitForNavigation(), keyboard(sort)]);
        expect(new URL(page.url()).searchParams.get('q')).toBe('Responsive Directory');
        expect(new URL(page.url()).searchParams.get('sort')).toBe('name');
        if (directoryWidth === 320) {
          await page.evaluate(() => document.documentElement.style.setProperty('font-size', '200%', 'important'));
          await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          const audit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
          expect(audit.violations).toEqual([]);
          await page.evaluate(() => document.documentElement.style.removeProperty('font-size'));
        }
      }
      await page.setViewportSize({width, height: 1000});
      // The overview and each resource show the Service management tabs openly.
      for (const [path, current] of data.service.map((path, index) => [path, index ? 'Continual improvement' : 'Overview'])) {
        for (const suffix of ['', `?service=${data.serviceFilter}&q=missing&page=2`]) {
          await visit(path + suffix);
          const nav = page.locator('nav[aria-label="Service management"]');
          await expect(nav).toBeVisible();
          await expect(nav.locator('[aria-current="page"]')).toHaveText(current);
          if (suffix) expect(unscoped(await nav.getByRole('link', { name: 'Continual improvement', exact: true }).getAttribute('href'))).toMatch(new RegExp(`\\?service=${data.serviceFilter}$`));
        }
      }
      for (const route of data.compliance) {
        await visit(route.path);
        await selected(width < 600 ? route.mobileSelected ?? route.selected : route.selected);
        await expect(page.locator(`.management-breadcrumbs a[href="${route.parent}"], .management-breadcrumbs a[href^="${route.parent}?scope_unit="]`)).toBeVisible();
        await page.screenshot({ path: `/screenshots/${name}-${width}-${route.selected}.png`, fullPage: true });
      }
      let checkedRoadmaps = 0;
      for (const [index, journey] of data.findingJourneys.entries()) {
        await visit(journey.source);
        await expect(page.locator('.module-navigation-desktop, .module-navigation-mobile').getByText('Correct and verify', { exact: true })).toHaveCount(0);
        await keyboard(page.getByRole('link', { name: journey.title, exact: true }));
        await expect(page).toHaveURL(url => unscoped(url.href) === journey.detail);
        await selected(width < 600 ? journey.mobileSelected : journey.selected);
        await expect(page.locator('#finding-actions')).toBeVisible();
        await expect(page.locator('#finding-verification')).toBeVisible();
        const roadmap = page.locator('.workflow-roadmap');
        if (await roadmap.count()) {
          await keyboard(roadmap.locator(':scope > summary'));
          const labels = roadmap.locator('.workflow-step-label');
          expect(await labels.count()).toBeGreaterThan(1);
          for (const label of await labels.all()) await expect(label).toBeVisible();
          await keyboard(roadmap.locator(':scope > summary'));
          checkedRoadmaps++;
        }
        const actionEntry = page.locator('#finding-disposition > summary').or(
          page.locator('section').filter({ has: page.locator('#finding-actions') }).getByRole('link', { name: 'Add', exact: true })
        );
        await expect(actionEntry).toBeVisible();
        await page.screenshot({ path: `/screenshots/${name}-${width}-finding-${index}.png`, fullPage: true });
        const sourceLink = page.locator('.management-breadcrumbs').getByRole('link', { name: journey.sourceLabel, exact: true });
        expect(unscoped(await sourceLink.getAttribute('href'))).toBe(journey.source);
        await keyboard(sourceLink);
        await expect(page).toHaveURL(url => unscoped(url.href) === journey.source);
      }
      expect(checkedRoadmaps).toBeGreaterThan(0);
      for (const [language, board, table, management] of [
        ['en', 'Kanban board', 'Table', 'Management'],
        ['pt-br', 'Quadro Kanban', 'Tabela', 'Gestão'],
        ['es', 'Tablero Kanban', 'Tabla', 'Gestión'],
      ]) {
        await context.addCookies([{ name: 'django_language', value: language, url: data.base }]);
        for (const path of data.lists) {
          await visit(path);
          await expect(page.locator('.page-header-eyebrow')).toHaveText(management);
        }
        await context.addCookies([{ name: 'sessionid', value: data.projectSession, url: data.base }]);
        await visit(data.scrum);
        await keyboard(page.getByRole('link', { name: board, exact: true }));
        await expect(page).toHaveURL(/view=kanban/);
        await expect(page.getByRole('link', { name: board, exact: true })).toHaveAttribute('aria-current', 'page');
        await visit(data.projects);
        await expect(page.getByRole('link', { name: table, exact: true })).toBeVisible();
        await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
      }
      expect(errors).toEqual([]);
      console.log(`${name} ${width}px: create, cancel, save, validation errors, historical/consolidated context, service filters, compliance, keyboard and en/pt/es labels passed`);
      await context.close();
    }
    await browser.close();
  }
})().catch(async error => {
  if (lastPage && !lastPage.isClosed()) {
    console.error(`Failed on ${lastPage.url()}`);
    await lastPage.screenshot({ path: '/screenshots/failure.png', fullPage: true });
    fs.writeFileSync('/screenshots/failure.html', await lastPage.content());
  }
  console.error(error);
  process.exit(1);
});
