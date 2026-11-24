const fs = require('node:fs');
const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { acquisitionScenario } = require('./acquisition-catalogs.browser.cjs');
const { hrefTo, submitAndWait } = require('./helpers');

test('need, planning, explicit supply, receipts, acceptance and reversal', async ({ page }, testInfo) => {
  test.skip(!process.env.ACQUISITION_EXECUTION_FIXTURE, 'Requires isolated execution seed and worker.');
  // The full purchasing lifecycle includes eight accessibility scans across widths and themes.
  test.setTimeout(480000);
  const fixture = JSON.parse(fs.readFileSync(process.env.ACQUISITION_FIXTURE, 'utf8'));
  await page.context().addCookies([{name:'sessionid',value:fixture.session,url:process.env.ACCEPTANCE_BASE_URL}]);
  await page.emulateMedia({reducedMotion: 'reduce'});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  // Both browsers share the seed: per-run descriptions keep each run's rows apart.
  const suffix = `${testInfo.project.name}-${Date.now().toString(36)}`;
  const scenario = await acquisitionScenario(page, {contractId: fixture.contract, suffix});
  await page.setViewportSize({width:1440,height:1000});
  async function create(kind, parent, description, source) {
    await page.goto(`/manage/portfolio/acquisition-items/new/?${kind}=${parent}&q=${encodeURIComponent(scenario.classificationDescription)}${source ? '&planned='+source : ''}`);
    await page.getByRole('link', {name:'Select 001',exact:true}).click();
    await page.locator('#id_description').fill(description);
    await page.locator('#id_reference_date').fill('2026-01-10');
    if (kind === 'need') {
      await page.locator('#id_unit').fill('unit');
      await page.locator('#id_minimum_state').selectOption('NONE');
      await page.locator('#id_maximum_state').selectOption('DEFINED');
      await page.locator('#id_maximum_quantity').fill('12');
      await page.locator('#id_amount_state').selectOption('NONE');
    }
    if (kind === 'action') await expect(page.locator('#id_maximum_quantity')).toHaveValue('12.000000');
    await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
    const row=page.getByRole('row').filter({hasText:description});
    const href=await row.getByRole('link',{name:`View item ${description}`,exact:true}).getAttribute('href');
    return new URL(href, page.url()).pathname.split('/').filter(Boolean).at(-1);
  }
  const needItem=await create('need',fixture.need,`Execution need ${suffix}`);
  const planned=await create('action',fixture.action,`Execution plan ${suffix}`,needItem);
  const supplyDescription = `Execution supply ${suffix}`;
  const supplied=await create('contract',fixture.contract,supplyDescription,planned);
  const detail=`/manage/portfolio/acquisition-items/${supplied}/`;
  const viewSupply = page.getByRole('link', {name: `View item ${supplyDescription}`, exact: true})
    .and(page.locator(`a${hrefTo(detail)}`));
  async function common(reason) {
    await page.locator('#id_effective_on').fill('2026-01-10');
    await page.locator('#id_reason').fill(reason);
  }
  await page.goto(detail);
  await page.getByRole('link',{name:'Declare / revise shared contract ceiling'}).click();
  await page.locator('#id_amount_state').selectOption('NONE');
  await page.locator('#id_instrument').selectOption(fixture.instrument);
  await common('No shared ceiling stipulated');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  const nextAction = page.locator('.workflow-next-action');
  await nextAction.getByRole('link',{name:'Formalize / revise supply conditions',exact:true}).click();
  await page.locator('#id_unit').fill('unit');
  await page.locator('#id_minimum_state').selectOption('NONE');
  await page.locator('#id_maximum_state').selectOption('DEFINED');
  await page.locator('#id_maximum_quantity').fill('10');
  await page.locator('#id_amount_state').selectOption('DEFINED');
  await page.locator('#id_maximum_amount').fill('100');
  await expect(page.locator('#id_currency')).toHaveValue('BRL');
  await page.locator('#id_instrument').selectOption(fixture.instrument);
  await common('Signed maximum-only supply');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  await nextAction.getByRole('link',{name:'Record provisional receipt',exact:true}).click();
  await page.locator('#id_quantity').fill('11');
  await page.locator('#id_amount').fill('90');
  await expect(page.locator('#id_currency')).toHaveValue('BRL');
  await page.locator('#id_evidence').fill('Acceptance document 001');
  await common('Confirmed receipt');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  await expect(page.locator('#id_quantity_error')).toContainText('Consumption exceeds the maximum quantity.');
  await expect(page.locator('#id_quantity_error')).toContainText('11 × unit');
  await expect(page.locator('#id_quantity_error')).toContainText('10 × unit');
  await expect(page.locator('#id_evidence')).toHaveValue('Acceptance document 001');
  await page.locator('[data-error-summary] a[href="#id_quantity"]').press('Enter');
  await expect(page.locator('#id_quantity')).toBeFocused();
  await page.locator('#id_quantity').fill('9');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  await expect(page.getByRole('link',{name:'Reverse',exact:true})).toBeVisible();
  await expect(page.getByRole('link',{name:'Record acceptance',exact:true})).toHaveCount(0);
  for (const width of [1440,768,390,320]) {
    await page.setViewportSize({width,height:1000});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBeTruthy();
    for (const theme of ['light','dark']) {
      await page.evaluate(value=>{document.documentElement.dataset.theme=value;},theme);
      const result=await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
      expect(result.violations).toEqual([]);
      await page.screenshot({path:testInfo.outputPath(`execution-${width}-${theme}.png`),fullPage:true});
    }
    if (width===768) {
      await page.evaluate(()=>{document.documentElement.style.fontSize='200%';});
      expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBeTruthy();
      await page.evaluate(()=>{document.documentElement.style.fontSize='';});
    }
    await page.keyboard.press('Tab');
    expect(await page.evaluate(()=>document.activeElement.tagName)).not.toBe('BODY');
  }
  await page.context().addCookies([{name:'sessionid',value:fixture.acceptor_session,url:process.env.ACCEPTANCE_BASE_URL}]);
  await page.goto(detail);
  await nextAction.getByRole('link',{name:'Record acceptance',exact:true}).click();
  await page.locator('#id_evidence').fill('Acceptance term 001');
  await common('Conforming delivery');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  await expect(page.getByRole('region', {name:'History'}).getByRole('cell', {name:/Definitive acceptance · 9/})).toBeVisible();
  await page.screenshot({path:testInfo.outputPath('definitive-acceptance-320.png'),fullPage:true});
  await page.goto('/manage/portfolio/acquisition-items/?view=accepted');
  await expect(viewSupply).toBeVisible();
  await viewSupply.click();
  await page.getByRole('link',{name:'Reverse',exact:true}).click();
  await common('Correct the recorded receipt');
  await submitAndWait(page, page.getByRole('button',{name:'Save',exact:true}));
  await expect(page.getByRole('region', {name:'History'}).getByText('Reversed',{exact:false}).first()).toBeVisible();
  await page.screenshot({path:testInfo.outputPath('reversal-320.png'),fullPage:true});
  await page.goto('/manage/portfolio/acquisition-items/?view=consumed');
  await expect(viewSupply).toHaveCount(0);
  await page.goto('/manage/portfolio/acquisition-items/?view=accepted');
  await expect(viewSupply).toHaveCount(0);
  await page.goto('/manage/portfolio/acquisition-items/?view=contracted');
  await expect(viewSupply).toBeVisible();
  expect(errors).toEqual([]);
});
