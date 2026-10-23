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
  page.on('pageerror', error => errors.push(error.message));
  try {
    expect((await page.goto(data.base + data.url)).status()).toBe(200);
    await page.locator('#id_name').fill('Work retained after session expiry');
    await page.locator('#id_description').fill('Unsaved institutional service description');
    // A selected file must survive too; no draft serialization can reproduce FileList.
    await page.locator('#id_name').evaluate(input => {
      const upload = document.createElement('input'); upload.type = 'file'; upload.id = 'session-test-file';
      input.form.append(upload);
    });
    await page.locator('#session-test-file').setInputFiles({name: 'evidence.txt', mimeType: 'text/plain', buffer: Buffer.from('fictional evidence')});
    const dialog = page.locator('#session-dialog');
    await expect(dialog).toBeVisible({timeout: 15000});
    await expect(dialog.locator('[data-session-warning]')).toBeVisible();
    await dialog.locator('[data-session-continue]').focus();
    await page.keyboard.press('Enter');
    await expect(dialog).not.toBeVisible();
    // Passive checks do not keep the server session alive.
    await expect(dialog.locator('[data-session-expired]')).toBeVisible({timeout: 18000});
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
    for (const width of [1440, 390]) {
      await page.setViewportSize({width, height: 1000});
      expect(await dialog.evaluate(node => node.getBoundingClientRect().width <= innerWidth)).toBe(true);
      const report = await new AxeBuilder({page}).include('#session-dialog').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
      expect(report.violations.map(item => ({id: item.id, nodes: item.nodes.map(node => node.target)}))).toEqual([]);
      await page.screenshot({path: `${data.artifacts}/session-expired-${width}.png`});
    }
    const reauthenticate = async username => {
      const tab = await context.newPage();
      tab.on('pageerror', error => errors.push(`Login tab: ${error.message}`));
      await tab.goto(data.base + '/account/login/');
      await tab.locator('[name=username]').fill(username);
      await tab.locator('[name=password]').fill('correct-horse-battery-staple');
      await tab.getByRole('button', {name: 'Sign in', exact: true}).click();
      try { await expect(tab).not.toHaveURL(/\/account\/login\//); }
      catch (error) { throw new Error(`Login failed. Browser errors: ${JSON.stringify(errors)}. ${error.message}`); }
      await tab.close();
    };
    await reauthenticate(data.other);
    await dialog.locator('[data-session-check]').click();
    await expect(dialog.locator('[data-session-account]')).toBeVisible();
    await reauthenticate(data.username);
    await dialog.locator('[data-session-check]').click();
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
    console.log('Session warning, expiry, HTMX/form/file preservation, account boundary, CSRF recovery, keyboard and desktop/mobile accessibility passed.');
  } finally { await browser.close(); }
})().catch(error => {console.error(error); process.exit(1);});
