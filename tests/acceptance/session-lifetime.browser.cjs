const playwright = require('@playwright/test');
const {expect} = playwright;
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await playwright[data.browser].launch();
  const context = await browser.newContext({locale: 'en-US', viewport: {width: 1440, height: 1000}});
  await context.addCookies([{name: 'sessionid', value: data.session, url: data.base}]);
  const page = await context.newPage();
  const errors = [];
  const sessionChecks = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    expect((await page.goto(data.base + data.url)).status()).toBe(200);
    const {user: originalAccount, idle} = JSON.parse(await page.locator('#session-lifetime').textContent());
    const expiryTimeout = (Math.ceil(idle) + 5) * 1000;
    page.on('response', async response => {
      if (new URL(response.url()).pathname !== '/account/session/') return;
      const state = await response.json().catch(() => ({}));
      sessionChecks.push({status: response.status(), method: response.request().method(),
        idle: state.idle, sameAccount: state.user === originalAccount});
      if (sessionChecks.length > 12) sessionChecks.shift();
    });
    await page.locator('#id_name').fill('Work retained after session expiry');
    await page.locator('#id_description').fill('Unsaved institutional service description');
    // A selected file must survive too; no draft serialization can reproduce FileList.
    await page.locator('#id_name').evaluate(input => {
      const upload = document.createElement('input'); upload.type = 'file'; upload.id = 'session-test-file';
      input.form.append(upload);
    });
    await page.locator('#session-test-file').setInputFiles({name: 'evidence.txt', mimeType: 'text/plain', buffer: Buffer.from('fictional evidence')});
    const dialog = page.locator('#session-dialog');
    await expect(dialog).toBeVisible({timeout: expiryTimeout});
    await expect(dialog.locator('[data-session-warning]')).toBeVisible();
    await dialog.locator('[data-session-continue]').focus();
    await page.keyboard.press('Enter');
    await expect(dialog).not.toBeVisible();
    // Passive checks do not keep the server session alive.
    await expect(dialog.locator('[data-session-expired]')).toBeVisible({timeout: expiryTimeout});
    const originalURL = page.url();
    const response = await page.request.get(data.base + '/account/session/');
    expect(response.status()).toBe(401);
    await page.evaluate(() => htmx.ajax('GET', '/manage/help/', {target: '#content'}));
    expect(page.url()).toBe(originalURL);
    await expect(page.locator('#id_name')).toHaveValue('Work retained after session expiry');
    await expect(page.locator('#id_description')).toHaveValue('Unsaved institutional service description');
    expect(await page.locator('#session-test-file').evaluate(input => input.files[0].name)).toBe('evidence.txt');
    await page.locator('#id_name').evaluate(input => input.form.requestSubmit());
    expect(page.url()).toBe(originalURL);
    // An unsuccessful check must give fresh feedback, including after a connection error.
    const check = dialog.locator('[data-session-check]');
    const loginLink = dialog.locator('[data-session-login]');
    await expect(loginLink).toHaveClass(/ui-button-primary/);
    await expect(loginLink).toHaveAccessibleName(data.login_label);
    await expect(check).not.toHaveClass(/ui-button-primary/);
    await expect(check).toHaveAccessibleName(data.check_label);
    const sessionURL = '**/account/session/';
    await page.route(sessionURL, route => route.abort());
    await check.click();
    await expect(dialog.locator('[data-session-error]')).toBeVisible();
    await expect(check).toBeFocused();
    await page.unroute(sessionURL);
    await check.click();
    await expect(dialog.locator('[data-session-error]')).not.toBeVisible();
    await expect(dialog.locator('[data-session-signed-out]')).toBeVisible();
    await expect(check).toBeFocused();
    // Keep a request pending to verify immediate progress and prevent duplicate clicks.
    let finishCheck;
    await page.route(sessionURL, route => new Promise(resolve => {
      finishCheck = async () => {
        await route.fulfill({status: 401, contentType: 'application/json', body: '{}'});
        resolve();
      };
    }));
    await Promise.all([page.waitForRequest('**/account/session/'), check.click()]);
    await expect(dialog.locator('[data-session-checking]')).toBeVisible();
    await expect(check).toBeDisabled();
    await expect(check).toHaveAttribute('aria-busy', 'true');
    await expect(check.locator('[data-session-check-ready]')).not.toBeVisible();
    await expect(check.locator('[data-session-check-pending]')).toBeVisible();
    await page.screenshot({path: `${data.artifacts}/session-checking.png`});
    await finishCheck();
    await expect(check).toBeEnabled();
    await expect(dialog.locator('[data-session-checking]')).not.toBeVisible();
    await expect(check).not.toHaveAttribute('aria-busy');
    await expect(check).toHaveAccessibleName(data.check_label);
    await expect(dialog.locator('[data-session-signed-out]')).toBeVisible();
    await expect(check).toBeFocused();
    // A user who moves to another control while waiting keeps that focus.
    await Promise.all([page.waitForRequest('**/account/session/'), check.click()]);
    await loginLink.focus();
    await finishCheck();
    await expect(check).toBeEnabled();
    await expect(loginLink).toBeFocused();
    await page.unroute(sessionURL);
    for (const response of [
      {status: 503, contentType: 'text/html', body: 'Service unavailable'},
      {status: 200, contentType: 'application/json', body: 'invalid JSON'},
    ]) {
      await page.route(sessionURL, route => route.fulfill(response));
      await check.click();
      await expect(dialog.locator('[data-session-error]')).toBeVisible();
      await expect(dialog.locator('[data-session-signed-out]')).not.toBeVisible();
      await expect(check).toBeEnabled();
      await expect(check).toBeFocused();
      await page.unroute(sessionURL);
    }
    // A request that never answers must time out and allow another attempt.
    await page.route(sessionURL, () => {});
    await check.click();
    await expect(dialog.locator('[data-session-checking]')).toBeVisible();
    await expect(dialog.locator('[data-session-error]')).toBeVisible({timeout: 15000});
    await expect(check).toBeEnabled();
    await expect(check).toBeFocused();
    await page.unroute(sessionURL);
    await check.click();
    await expect(dialog.locator('[data-session-signed-out]')).toBeVisible();
    await expect(dialog.locator('[data-session-error]')).not.toBeVisible();
    for (const width of [1440, 390]) {
      await page.setViewportSize({width, height: 1000});
      expect(await dialog.evaluate(node => node.getBoundingClientRect().width <= innerWidth)).toBe(true);
      const report = await new AxeBuilder({page}).include('#session-dialog').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
      expect(report.violations.map(item => ({id: item.id, nodes: item.nodes.map(node => node.target)}))).toEqual([]);
      await page.screenshot({path: `${data.artifacts}/session-expired-${width}.png`});
    }
    const reauthenticate = async username => {
      // Exercise the actual recovery action, including its new-tab behavior.
      const [tab] = await Promise.all([context.waitForEvent('page'), loginLink.click()]);
      tab.on('pageerror', error => errors.push(`Login tab: ${error.message}`));
      await expect(tab).toHaveURL(data.base + '/account/login/');
      await tab.locator('[name=username]').fill(username);
      await tab.locator('[name=password]').fill('correct-horse-battery-staple');
      await Promise.all([
        tab.waitForNavigation({waitUntil:'domcontentloaded'}),
        tab.locator('form:has([name=username]) button[type=submit]').click(),
      ]);
      try { await expect(tab).not.toHaveURL(/\/account\/login\//); }
      catch (error) { throw new Error(`Login failed. Browser errors: ${JSON.stringify(errors)}. ${error.message}`); }
      await tab.close();
    };
    await reauthenticate(data.other);
    await dialog.locator('[data-session-check]').click();
    await expect(dialog.locator('[data-session-account]')).toBeVisible();
    await reauthenticate(data.username);
    // Returning from the login tab can recover automatically before a manual
    // click. Never wait for that hidden button until the new session expires.
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    try { await expect(dialog).not.toBeVisible(); }
    catch (error) { throw new Error(`Session recovery failed. Checks: ${JSON.stringify(sessionChecks)}. ${error.message}`); }
    // Exercise manual recovery separately while the server session is active.
    await page.route(sessionURL, route => route.fulfill({status: 401, contentType: 'application/json', body: '{}'}));
    await expect.poll(async () => {
      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      return dialog.locator('[data-session-signed-out]').isVisible();
    }).toBe(true);
    await page.unroute(sessionURL);
    await check.click();
    await expect(dialog).not.toBeVisible();
    await expect(page.locator('#id_name')).toHaveValue('Work retained after session expiry');
    const csrf = await page.locator('input[name=csrfmiddlewaretoken]').first().inputValue();
    expect((await page.request.post(data.base + '/account/session/', {headers: {'X-CSRFToken': csrf}})).status()).toBe(200);
    // Board reason dialogs use local method=dialog forms; Cancel must work offline.
    await page.route('**/account/session/', route => route.abort());
    await page.evaluate(() => {
      const reason = document.createElement('dialog'); reason.id = 'reason-test';
      reason.innerHTML = '<form method="dialog"><button>Cancel reason</button></form>';
      document.body.append(reason); reason.showModal();
    });
    await page.getByRole('button', {name: 'Cancel reason', exact: true}).click();
    await expect(page.locator('#reason-test')).not.toBeVisible();
    await expect(dialog).not.toBeVisible();
    await page.unroute('**/account/session/');
    expect(errors).toEqual([]);
    console.log('Session warning, expiry, check progress, expired/error/timeout feedback, retry, HTMX/form/file preservation, account boundary, CSRF recovery, keyboard and desktop/mobile accessibility passed.');
  } finally { await browser.close(); }
})().catch(error => {console.error(error); process.exit(1);});
