const fs = require('node:fs');
const {execFileSync} = require('node:child_process');
const {test, expect} = require('@playwright/test');

test("versions, projects, and releases pass through testing, pilot, and production", async ({page}) => {
  test.skip(!process.env.RELEASE_FIXTURE, 'Requires a release fixture and an isolated database');
  test.setTimeout(120000);
  const fixture = JSON.parse(fs.readFileSync(process.env.RELEASE_FIXTURE, 'utf8'));
  const baseURL = process.env.ACCEPTANCE_BASE_URL;
  await page.context().addCookies([{name:'sessionid', value:fixture.session, url:baseURL}]);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(`/manage/management/releases/records/versions/${fixture.version}/`);
  await expect(page.getByRole('heading', {name:/Product X.*2.0/})).toBeVisible();
  await expect(page.getByRole('heading', {name:'Projetos contribuintes'})).toBeVisible();
  await page.locator('#compare-version').selectOption({label:'1.0.0'});
  await page.getByRole('button', {name:'Comparar', exact:true}).click();
  await expect(page.getByRole('cell', {name:'Platform with new digital services', exact:true})).toBeVisible();
  const releaseURL = `/manage/management/releases/${fixture.release}/`;
  await page.goto(releaseURL);
  await page.getByRole('button', {name:'Aprovar lançamento', exact:true}).click();
  await expect(page.getByRole('alert')).toContainText('Operação registrada.');
  for (const [index, stage] of fixture.stages.entries()) {
    execFileSync(process.env.RELEASE_PYTHON || '.venv/bin/python', ['tests/acceptance/releases.executor.py', stage], {env:process.env});
    await page.goto(`/manage/management/releases/records/stages/${stage}/`);
    await expect(page.getByText('Implantada — aguarda aceite', {exact:true})).toBeVisible();
    await page.locator('#notes-accept-stage').fill('Validação funcional concluída. Disponibilização autorizada.');
    await page.getByRole('button', {name:'Aceitar e disponibilizar', exact:true}).click();
    await expect(page.getByRole('alert')).toContainText('Operação registrada.');
    await expect(page.getByText('Disponibilizada', {exact:true})).toBeVisible();
    const response = await page.request.get('/api/v1/management/deployment-states/?all_destinations=true');
    expect(response.ok()).toBeTruthy();
    const payload = await response.json();
    const states = payload.results || payload;
    const general = states.find(row => row.product === fixture.product && row.target_environment === fixture.targets[2]);
    expect(general.available).toBe(index < 2 ? fixture.old : fixture.version);
    if (index === 1) {
      const pilot = states.find(row => row.product === fixture.product && row.target_environment === fixture.targets[1]);
      expect(pilot.available).toBe(fixture.version);
    }
  }
  await page.goto(releaseURL);
  await expect(page.getByText('Concluída', {exact:true}).first()).toBeVisible();
  await page.screenshot({path:test.info().outputPath('releases-acceptance.png'), fullPage:true});
  await page.goto(`/manage/portfolio/projects/${fixture.project}/views/gantt/`);
  await expect(page.locator('main').getByRole('heading', {name:'Cronograma', exact:true})).toBeVisible();
  await page.setViewportSize({width:390,height:844});
  await page.goto('/manage/management/releases/');
  await expect(page.getByRole('heading', {name:'Lançamentos', exact:true})).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  expect(errors).toEqual([]);
});
