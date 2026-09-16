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
  await page.getByRole('button', {name:'Entrar', exact:true}).click();
}
async function csrf(page) {
  return (await page.context().cookies()).find(cookie => cookie.name === 'csrftoken').value;
}

test('empty passwords cannot reset lockout', async ({page}) => {
  for(let i=0;i<4;i++) await login(page, 'victim', 'wrong-password');
  await login(page, 'victim', '');
  await login(page, 'victim');
  await expect(page).toHaveURL(/account\/login/);
  await expect(page.getByText(/Muitas tentativas/)).toBeVisible();
});

test('contingency MFA enrollment uses real QR and confirmation', async ({page}) => {
  await login(page, 'contingency');
  await expect(page).toHaveURL(/mfa\/setup/);
  const image = page.getByRole('img', {name:/QR Code/});
  await expect(image).toBeVisible();
  expect((await page.request.get(await image.getAttribute('src'))).ok()).toBeTruthy();
  const secret = (await page.locator('code').innerText()).replace(/\s+/g, '');
  const token = new OTPAuth.TOTP({secret:OTPAuth.Secret.fromBase32(secret), digits:6, period:30}).generate();
  await page.locator('[name=totp]').fill(token);
  await page.getByRole('button', {name:'Confirmar e continuar'}).click();
  await expect(page).not.toHaveURL(/mfa\/setup/);
});

test('integration secrets stay masked and TLS cannot be disabled', async ({page}) => {
  await login(page, 'operator');
  await page.goto(`/admin/integrations/glpiconnection/${fixture.connection}/change/`);
  await expect(page.locator('input[name=app_token]')).toHaveValue('');
  await expect(page.locator('[name=verify_tls]')).toHaveCount(0);
  const headers = {'X-CSRFToken':await csrf(page)};
  const result = await page.request.patch(`/api/v1/settings/integrations/connections/${fixture.connection}/`, {data:{verify_tls:false}, headers});
  expect(result.status()).toBe(400);
  await page.goto('/admin/integrations/glpiwebhooksubscription/add/');
  await page.locator('[name=connection]').selectOption(fixture.connection);
  await page.locator('[name=item_type]').selectOption('Computer');
  await page.locator('input[name=_save]').click();
  await expect(page.getByText('Salve este segredo na configuração do webhook GLPI. Ele é exibido apenas uma vez.')).toBeVisible();
  await expect(page.locator('code')).toHaveCount(2);
});

test('release review is independent and downloads contain verified bytes', async ({page, browser, baseURL}) => {
  await login(page, 'operator');
  await page.goto(`/manage/management/releases/records/versions/${fixture.version}/`);
  const approve = page.getByRole('button', {name:/Aprovar versão|Aprovar versao|Aprovar/}).first();
  await expect(approve).toBeVisible();
  await approve.click();
  await expect(page.getByText('The reviewer must differ from the version creator and owner.')).toBeVisible();
  const context = await browser.newContext({locale: "pt-BR", baseURL});
  const reviewer = await context.newPage();
  await login(reviewer, 'reviewer');
  await reviewer.goto(`/manage/management/releases/records/versions/${fixture.version}/`);
  await reviewer.getByRole('button', {name:/Aprovar/}).first().click();
  await expect(reviewer.getByRole('alert')).toContainText('Operação registrada.');
  const download = reviewer.getByRole('link', {name:/Baixar/}).first();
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
  const headers = {'X-CSRFToken':await csrf(page)};
  for(let i=0;i<2;i++) {
    const response = await page.request.post('/manage/operation/exports/create/CSV/', {headers, maxRedirects:0});
    expect(response.status()).toBe(302);
  }
  const blocked = await page.request.post('/manage/operation/exports/create/CSV/', {headers, maxRedirects:0});
  expect(blocked.status()).toBe(429);
  expect(blocked.headers()['retry-after']).toBeTruthy();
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
  await page.getByLabel('Arquivo CSV').setInputFiles({name:'security.csv', mimeType:'text/csv', buffer:Buffer.from(csv)});
  await page.getByRole('button', {name:'Enviar para validação'}).click();
  await expect(page.getByRole('button', {name:'Confirmar importação'})).toBeVisible({timeout:60000});
  await expect(page.getByRole('row').filter({hasText:number})).toBeVisible();
  await page.getByRole('button', {name:'Confirmar importação'}).click();
  await expect.poll(async () => {
    await page.reload();
    return page.locator('#import-status-summary .content-heading').innerText();
  }, {timeout:60000}).toContain('Concluída');
  await page.screenshot({path:test.info().outputPath('confirmed-import.png'), fullPage:true});
});
