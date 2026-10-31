const fs = require('node:fs');
const path = require('node:path');
const { chromium, firefox, expect } = require('@playwright/test');

const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await ({ chromium, firefox }[data.engine]).launch();
  try {
    const context = await browser.newContext({baseURL: data.base, locale: 'en-US'});
    await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/static/**', route => {
      const file = path.resolve('static', new URL(route.request().url()).pathname.slice('/static/'.length));
      if (!file.startsWith(path.resolve('static') + path.sep) || !fs.existsSync(file)) return route.abort();
      const types = {'.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml', '.woff2': 'font/woff2'};
      return route.fulfill({body: fs.readFileSync(file), contentType: types[path.extname(file)] || 'application/octet-stream'});
    });
    await page.goto(data.tasks);
    await page.locator('[data-dialog-open="command-palette"]').click();
    const palette = page.locator('#command-palette');
    const input = palette.locator('input');
    const searchPattern = `**${data.search}?*`;
    let finishSearch;
    await page.route(searchPattern, route => new Promise(resolve => {
      finishSearch = async () => { await route.continue(); resolve(); };
    }));
    await Promise.all([page.waitForRequest(searchPattern), input.fill(data.projectTitle)]);
    await expect(palette.getByRole('option')).toHaveCount(0);
    const originalURL = page.url();
    await input.press('Enter');
    expect(page.url()).toBe(originalURL);
    await finishSearch();
    await page.unroute(searchPattern);
    await expect(palette.getByRole('option', {name: new RegExp(data.projectTitle)})).toBeVisible();
    await Promise.all([
      page.waitForURL(url => url.pathname === data.project),
      input.press('Enter'),
    ]);
    // Real empty results and failed requests still offer useful destinations.
    await page.locator('[data-dialog-open="command-palette"]').click();
    await input.fill('no-such-usability-record-938472');
    await expect(palette.getByText('Try one of these pages', {exact: true})).toBeVisible();
    await expect(palette.getByRole('option', {name: 'Open the Help Center Help', exact: true})).toBeVisible();
    await page.route(searchPattern, route => route.fulfill({status: 503, body: '{}'}));
    await input.fill('unavailable-usability-record-938472');
    await expect(palette.getByText('Try one of these pages', {exact: true})).toBeVisible();
    await page.unroute(searchPattern);
    await palette.locator('[data-dialog-close]').click();

    await page.locator('[data-dialog-open="notification-drawer"]').click();
    const drawer = page.locator('#notification-drawer');
    const chip = value => drawer.locator(`[data-filter-value="${value}"]`);
    const entry = key => drawer.locator('.notification-entry').filter({has: page.locator(`form[action^="${data.readOne[key]}"]`)});
    const markOne = async key => {
      const form = drawer.locator(`form[action^="${data.readOne[key]}"]`);
      await Promise.all([
        page.waitForResponse(response => new URL(response.url()).pathname === data.readOne[key] && response.request().method() === 'POST'),
        form.locator('button').click(),
      ]);
      await expect(form).toHaveCount(0);
    };
    const markAll = async severity => {
      const form = drawer.locator('.notification-drawer-actions');
      await expect(form.locator('[data-read-all-severity]')).toHaveValue(severity);
      const [response] = await Promise.all([
        page.waitForResponse(response => new URL(response.url()).pathname === data.readAll && response.request().method() === 'POST'),
        form.locator('button').click(),
      ]);
      expect(new URLSearchParams(response.request().postData()).get('severity')).toBe(severity);
      await expect(chip(severity)).toHaveAttribute('aria-pressed', 'true');
    };
    await expect(chip('ACTION').locator('[data-filter-count]')).toHaveText('2');
    await chip('CRITICAL').click();
    await expect(entry('info')).not.toBeVisible();
    await markOne('critical_one');
    await expect(chip('CRITICAL')).toHaveAttribute('aria-pressed', 'true');
    await expect(entry('info')).not.toBeVisible();
    await markAll('CRITICAL');
    await expect(drawer.locator('.notification-entry[data-severity="CRITICAL"] form')).toHaveCount(0);
    await expect(entry('info')).not.toBeVisible();
    await chip('ACTION').click();
    await expect(entry('returned')).toBeVisible();
    await expect(entry('warning')).not.toBeVisible();
    await markOne('returned');
    await expect(chip('ACTION')).toHaveAttribute('aria-pressed', 'true');
    await expect(chip('ACTION').locator('[data-filter-count]')).toHaveText('1');
    await markAll('ACTION');
    await expect(drawer.locator('.notification-entry[data-severity="ACTION"] form')).toHaveCount(0);
    await chip('unread').click();
    await expect(chip('unread').locator('[data-filter-count]')).toHaveText('2');
    await expect(entry('info')).toBeVisible();
    await expect(entry('warning')).toBeVisible();
    await page.screenshot({path: path.join(data.artifacts, 'notification-triage.png')});
    await drawer.locator('[data-dialog-close]').click();

    await page.goto(data.gantt);
    const comparison = page.locator('details').filter({has: page.locator('#baseline')});
    await expect(comparison).not.toHaveAttribute('open', '');
    await comparison.locator('summary').click();
    await comparison.locator('select').selectOption(data.baseline);
    await Promise.all([
      page.waitForURL(url => url.searchParams.get('baseline') === data.baseline),
      comparison.getByRole('button', {name: 'Compare', exact: true}).click(),
    ]);
    await expect(comparison).toHaveAttribute('open', '');
    await expect(comparison.locator('table')).toBeVisible();
    await expect(comparison.locator('select')).toHaveValue(data.baseline);
    await comparison.scrollIntoViewIfNeeded();
    await expect(comparison.locator('table')).toBeInViewport();
    await page.screenshot({path: path.join(data.artifacts, 'baseline-comparison.png')});
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
