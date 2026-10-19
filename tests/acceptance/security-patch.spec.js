const {test, expect} = require('@playwright/test');
const OTPAuth = require('otpauth');
const fs = require('node:fs');

const fixturePath = process.env.SECURITY_FIXTURE;
test.skip(!fixturePath, 'Requires disposable security fixtures');
const fixture = fixturePath ? JSON.parse(fs.readFileSync(fixturePath, 'utf8')) : {};

async function login(page, name, password='SecurityBrowser!2026') {
  await page.goto('/account/login/');
  await page.locator('[name=username]').fill(`security.${name}`);
  await page.locator('[name=password]').fill(password);
  // Wait for the login POST so a following navigation cannot abort it.
  await Promise.all([
    page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === '/account/login/'),
    page.getByRole('button', {name:'Sign in', exact:true}).click(),
  ]);
}
async function csrf(page) {
  return (await page.context().cookies()).find(cookie => cookie.name === 'csrftoken').value;
}

test('empty passwords cannot reset lockout', async ({page}) => {
  for(let i=0;i<4;i++) await login(page, 'victim', 'wrong-password');
  await login(page, 'victim', '');
  await login(page, 'victim');
  await expect(page).toHaveURL(/account\/login/);
  await expect(page.getByText(/Many authentication attempts/)).toBeVisible();
});

test('contingency MFA enrollment uses real QR and confirmation', async ({page}) => {
  await login(page, 'contingency');
  await expect(page).toHaveURL(/mfa\/setup/);
  const image = page.getByRole('img', {name:/QR code/i});
  await expect(image).toBeVisible();
  expect((await page.request.get(await image.getAttribute('src'))).ok()).toBeTruthy();
  const secret = (await page.locator('code').innerText()).replace(/\s+/g, '');
  const token = new OTPAuth.TOTP({secret:OTPAuth.Secret.fromBase32(secret), digits:6, period:30}).generate();
  await page.locator('[name=totp]').fill(token);
  await page.getByRole('button', {name:'Confirm and continue'}).click();
  await expect(page).not.toHaveURL(/mfa\/setup/);
});

test('integration secrets stay masked and TLS cannot be disabled', async ({page}) => {
  await login(page, 'operator');
  await page.goto(`/admin/integrations/glpiconnection/${fixture.connection}/change/`);
  await expect(page.locator('input[name=app_token]')).toHaveValue('');
  await expect(page.locator('[name=verify_tls]')).toHaveCount(0);
  const headers = {'X-CSRFToken':await csrf(page)};
  const result = await page.request.patch(`/api/v1/settings/integrations/glpi/${fixture.connection}/`, {data:{verify_tls:false}, headers});
  expect(result.status()).toBe(400);
  await page.goto('/admin/integrations/glpiwebhooksubscription/add/');
  await page.locator('[name=connection]').selectOption(fixture.connection);
  await page.locator('[name=item_type]').selectOption('Computer');
  await page.locator('input[name=_save]').click();
  await expect(page.getByText('Save this secret in the GLPI webhook configuration. It is shown only once.')).toBeVisible();
  await expect(page.locator('code')).toHaveCount(2);
});

test('release review is independent and downloads contain verified bytes', async ({page, browser, baseURL}) => {
  await login(page, 'operator');
  await page.goto(`/manage/management/releases/records/versions/${fixture.version}/`);
  const approve = page.getByRole('button', {name:/Approve version|Approve/}).first();
  await expect(approve).toBeVisible();
  await approve.click();
  await expect(page.getByText('The reviewer must differ from the version creator and owner.')).toBeVisible();
  const context = await browser.newContext({locale: "en-US", baseURL});
  const reviewer = await context.newPage();
  await login(reviewer, 'reviewer');
  await reviewer.goto(`/manage/management/releases/records/versions/${fixture.version}/`);
  await reviewer.getByRole('button', {name:/Approve/}).first().click();
  await expect(reviewer.getByRole('alert')).toContainText('Version approved.');
  const download = reviewer.getByRole('link', {name:/Download/}).first();
  const response = await reviewer.request.get(await download.getAttribute('href'));
  expect(response.status()).toBe(200);
  expect(await response.text()).toBe('Verified browser artifact');
  await reviewer.screenshot({path:test.info().outputPath("verified-release.png"), fullPage:true});
  await context.close();
});

test('imports render and export admission rejects a third pending job', async ({page}) => {
  await login(page, 'operator');
  await page.goto('/manage/operation/imports/create/');
  await expect(page.locator('input[type=file]')).toBeVisible();
  // security.seed.py leaves two exports pending; HTML admission warns and redirects to the list.
  const headers = {'X-CSRFToken':await csrf(page)};
  const blocked = await page.request.post('/manage/operation/exports/create/CSV/', {headers, maxRedirects:0});
  expect(blocked.status()).toBe(302);
  expect(new URL(blocked.headers().location, page.url()).pathname).toBe('/manage/operation/exports/');
  await page.goto('/manage/operation/exports/');
  await expect(page.getByRole('alert').filter({hasText:'Your previous requests are still being processed. Try again in 1 minute.'})).toBeVisible();
  await expect(page.locator('main tbody tr')).toHaveCount(2);
});

test('CSV import commits through staging and worker confirmation', async ({page}) => {
  test.setTimeout(90000);
  page.on('dialog', dialog => dialog.accept());
  await login(page, 'operator');
  await page.goto('/manage/operation/imports/create/');
  const number = `SEC-${Date.now()}`;
  const csv = [
    'number;year;supplier_name;tax_id;tax_country;object;unit;start_date;end_date;value',
    `${number};2026;Security supplier;11222333000181;BR;Security browser import;SEC;2026-01-01;2027-12-31;1000`,
  ].join('\n');
  await page.getByLabel('CSV file').setInputFiles({name:'security.csv', mimeType:'text/csv', buffer:Buffer.from(csv)});
  await page.getByRole('button', {name:'Send to validation'}).click();
  await expect(page.getByRole('button', {name:'Confirm import'})).toBeVisible({timeout:60000});
  await expect(page.getByRole('row').filter({hasText:number})).toBeVisible();
  await page.getByRole('button', {name:'Confirm import'}).click();
  await expect.poll(async () => {
    await page.reload();
    return page.locator('#import-status-summary .content-heading').innerText();
  }, {timeout:60000}).toContain('Completed');
  await page.screenshot({path:test.info().outputPath('confirmed-import.png'), fullPage:true});
});
