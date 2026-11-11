const fs = require('node:fs');
const {chromium, firefox, webkit, expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
(async () => {
  const data = JSON.parse(fs.readFileSync(0, 'utf8'));
  const browser = await ({chromium, firefox, webkit})[data.engine].launch();
  const contexts = [], errors = [];
  const results = {status:'RUNNING', engine:data.engine, phase:data.phase, surfaces:[], mutations:[]};
  const create = async (actor, options={}) => {
    const context = await browser.newContext({baseURL:data.baseURL, locale:'pt-BR', reducedMotion:'reduce', ...options});
    contexts.push(context);
    await context.addCookies([{name:'sessionid',value:data.sessions[actor],url:data.baseURL}]);
    const page = await context.newPage();
    page.on('pageerror', error => errors.push(error.message));
    page.on('dialog', dialog => dialog.accept());
    return page;
  };
  const capture = async (page,name) => {
    for (const width of [1440,768,390,320]) {
      await page.setViewportSize({width,height:960});
      // A preceding panel screenshot can leave an unrelated link partly behind the sticky bar.
      // Audit a stable viewport; keyboard focus and scrolling are exercised by the journey itself.
      await page.evaluate(() => scrollTo({top:0,behavior:'instant'}));
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1)).toBe(true);
      const audit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(audit.violations,`${name}/${width}`).toEqual([]);
      if ([1440,390].includes(width)) {
        await page.screenshot({path:`/artifacts/${name}-${width}.png`,fullPage:true});
        const focus = name.startsWith('contract-') ? '#contract-monitoring' : name.startsWith('process-') ? '#process-open-incidents' : null;
        if (focus) await page.locator(focus).screenshot({path:`/artifacts/${name}-panel-${width}.png`});
      }
      results.surfaces.push({name,width,axeViolations:audit.violations.length});
    }
    await page.evaluate(() => document.documentElement.style.setProperty('font-size','200%','important'));
    await page.screenshot({path:`/artifacts/${name}-text200.png`,fullPage:true});
    const overflow = await page.evaluate(() => [...document.querySelectorAll('body, body *')].filter(el => el.checkVisibility() && getComputedStyle(el).overflowX==='visible' && (el.getBoundingClientRect().right > innerWidth+1 || el.scrollWidth > el.clientWidth+1)).map(el => ({tag:el.tagName,id:el.id,cls:el.className,text:el.textContent.slice(0,50),right:el.getBoundingClientRect().right,width:el.clientWidth,scroll:el.scrollWidth,minWidth:getComputedStyle(el).minWidth})).slice(0,40));
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1),{message:JSON.stringify(overflow)}).toBe(true);
    await page.evaluate(() => document.documentElement.style.removeProperty('font-size'));
  };
  const submit = async (page, form) => Promise.all([page.waitForNavigation(), form.locator('button[type="submit"], button:not([type])').last().click()]);
  const post = async (page,url,form) => {
    const cookie = (await page.context().cookies()).find(c => c.name==='csrftoken');
    return page.context().request.post(url,{headers:{'X-CSRFToken':cookie.value,Referer:page.url()},form});
  };
  try {
    if (data.phase==='result') {
      const operator = await create('operator');
      await operator.goto(data.instance);
      await expect(operator.locator('#process-open-incidents')).toContainText('Nenhum incidente aberto.');
      await expect(operator.locator('#process-resolved-incidents > summary')).toContainText('(6)');
      await expect(operator.locator('#process-resolved-incidents')).not.toHaveAttribute('open','');
      await expect(operator.locator(`form[action^="${data.correct}"]`)).toHaveCount(0);
      await expect(operator.locator('main header')).toContainText('Conclu');
      await capture(operator,'process-completed');
    } else {
      const manager = await create('manager');
      await manager.goto(data.assessments);
      await expect(manager.getByRole('link',{name:'Avaliações pendentes (2)',exact:true})).toHaveAttribute('aria-current','page');
      await expect(manager.locator('main table tbody tr')).toHaveCount(2);
      await expect(manager.getByRole('link',{name:/Minha vez/})).toHaveCount(0);
      await expect(manager.locator('.assessment-user-roles')).toHaveCount(2);
      await expect(manager.locator('.assessment-user-roles').first()).toContainText('Executor');
      await expect(manager.locator('.assessment-user-roles').first()).toContainText('Gestor do programa');
      await expect(manager.getByRole('link',{name:/^Executar avaliação de /})).toBeVisible();
      await capture(manager,'assessment-pending');
      await manager.goto(data.campaign);
      await expect(manager.getByRole('link',{name:/Minha vez/})).toHaveCount(0);
      await expect(manager.locator('main table tbody tr')).toHaveCount(2);
      await expect(manager.locator('.assessment-user-roles').first()).toContainText('Executor');
      await expect(manager.locator('.assessment-user-roles').first()).toContainText('Gestor do programa');
      await expect(manager.getByRole('link',{name:'Executar avaliação',exact:true})).toBeVisible();
      await capture(manager,'campaign-pending');
      await manager.goto(data.assessments);
      // Submit real historical filters from the pending list.
      await manager.locator('.filter-options > summary').click();
      const unfiltered = manager.url();
      await manager.locator('#list-filter-focus').selectOption('latest-approved');
      expect(manager.url()).toBe(unfiltered);
      await Promise.all([manager.waitForNavigation(),manager.getByRole('button',{name:'Aplicar filtros',exact:true}).click()]);
      await expect(manager.locator('main table tbody tr')).toHaveCount(1);
      await expect(manager.getByRole('link',{name:'Todas as avaliações e histórico (1)',exact:true})).toHaveAttribute('aria-current','page');
      await expect(manager.locator('main table tbody tr')).toContainText('Aprovad');
      if (await manager.locator('.filter-options').getAttribute('open') !== null) await manager.locator('.filter-options > summary').click();
      await capture(manager,'assessment-filtered-history');
      await manager.goto(data.assessments+'?assessments=pending');
      await manager.locator('#list-filter-q').fill('sem-correspondencia-alguma');
      await Promise.all([manager.waitForNavigation(),manager.locator('#list-filter-q').press('Enter')]);
      const empty = manager.locator('.empty-state');
      await expect(empty).toContainText('filtros');
      await expect(empty).not.toContainText('Nenhuma avaliação precisa da sua ação agora.');
      await empty.getByRole('link',{name:'Limpar filtros',exact:true}).click();
      await expect(manager.getByRole('link',{name:'Avaliações pendentes (2)',exact:true})).toHaveAttribute('aria-current','page');
      await manager.goto(data.assessments+'?assessments=all');
      results.filterRecovery = true;
      await manager.getByRole('link',{name:'Todas as avaliações e histórico (4)',exact:true}).click();
      await expect(manager.locator('main table tbody tr')).toHaveCount(4);
      const reviewer = await create('reviewer');
      await reviewer.goto(data.assessments+'?assessments=pending');
      await expect(reviewer.locator('.assessment-user-roles').filter({hasText:'Revisor'})).toHaveCount(1);
      const reviewLink=reviewer.getByRole('link',{name:/^Revisar avaliação de /});
      await reviewLink.focus();
      await Promise.all([reviewer.waitForNavigation(),reviewer.keyboard.press('Enter')]);
      const returnForm=reviewer.locator(`form[action^="${data.returnAssessment}"]`);
      const returnDetails=returnForm.locator('xpath=ancestor::details[1]');
      if (await returnDetails.count() && await returnDetails.getAttribute('open') === null) {
        await returnDetails.locator(':scope > summary').click();
      }
      await returnForm.locator('textarea').fill('Detalhar a evidência de acesso.');
      await submit(reviewer,returnForm);
      await reviewer.goto(data.assessments+'?assessments=pending');
      await expect(reviewer.locator('main table tbody tr')).toHaveCount(2);
      await expect(reviewer.getByRole('link',{name:/^Revisar avaliação de /})).toHaveCount(0);
      await reviewer.goto(data.campaign);
      await expect(reviewer.locator('main table tbody tr')).toHaveCount(2);
      await expect(reviewer.getByRole('link',{name:'Revisar avaliação',exact:true})).toHaveCount(0);
      await manager.goto(data.assessments+'?assessments=pending');
      await expect(manager.locator('main table tbody tr')).toHaveCount(2);
      results.mutations.push('reviewer returned assessment from global inbox; executor receives next turn');

      await manager.goto(data.control);
      for (const name of ['owner','services','products','applications','configuration_items','processes','contracts']) {
        const field = manager.locator(`#id_${name}_picker`);
        const disclosure = field.locator('xpath=ancestor::details[1]');
        if (await disclosure.count() && await disclosure.getAttribute('open') === null) {
          await disclosure.locator(':scope > summary').focus();
          await manager.keyboard.press('Enter');
        }
        await expect(field).toBeVisible();
      }
      await manager.locator('#id_services_search').press('ArrowDown');
      await manager.locator('#id_services_search').fill('protecao');
      await expect(manager.locator('[data-field-name="services"] .ts-dropdown [data-selectable]'))
        .toHaveText(['SVC-PROTECAO · Proteção de dados']);
      await manager.locator('#id_services_search').press('Enter');
      await manager.locator('#id_services_search').fill('nenhuma-correspondencia');
      await expect(manager.locator('#id_services option:checked')).toHaveCount(2);
      await expect(manager.locator('[data-field-name="services"] [data-searchable-empty]')).toBeVisible();
      await expect(manager.locator(`#id_services option[value="${data.foreignService}"]`)).toHaveCount(0);
      await manager.locator('#id_contracts_search').press('ArrowDown');
      await manager.locator('#id_contracts_search').fill('INTEGRITY-1');
      await manager.locator(`[data-field-name="contracts"] .ts-dropdown [data-value="${data.contractID}"]`).click();
      await capture(manager,'control-link-search');
      await submit(manager,manager.locator('form').filter({has:manager.locator('#id_owner')}).first());
      await manager.goto(data.control);
      await expect(manager.locator('#id_services option:checked')).toHaveCount(2);
      const controls = await manager.locator('form').filter({has:manager.locator('#id_owner')}).first().evaluate(form => Object.fromEntries(new FormData(form)));
      const forged = await post(manager,data.control,{...controls,services:data.foreignService});
      expect(forged.status()).toBe(200);
      await manager.reload();
      await expect(manager.locator('#id_services option:checked')).toHaveCount(2);
      const fallback = await create('manager',{javaScriptEnabled:false});
      await fallback.goto(data.control);
      await expect(fallback.locator('#id_services_search')).not.toBeVisible();
      await fallback.locator('#id_services').selectOption(data.services);
      await submit(fallback,fallback.locator('form').filter({has:fallback.locator('#id_owner')}).first());
      results.mutations.push('accent-insensitive service and contract search; choices saved; foreign service rejected; native fallback saved');

      const inspector = await create('inspector');
      await inspector.goto(data.contract);
      await expect(inspector.locator('#contract-monitoring')).toHaveAttribute('open','');
      await expect(inspector.locator('#contract-monitoring-history')).not.toHaveAttribute('open','');
      await expect(inspector.locator('#contract-monitoring-history > summary')).toContainText('Histórico de acompanhamentos (5)');
      await capture(inspector,'contract-pending');
      const submission=inspector.locator(`form[action^="${data.submitContract}"]`);
      await submission.locator('xpath=ancestor::details[1]').locator(':scope > summary').focus();
      await inspector.keyboard.press('Enter');
      await capture(inspector,'contract-submit');
      await submission.locator('select').selectOption(data.contractReviewer);
      await submit(inspector,submission);
      const contractReviewer=await create('contractReviewer');
      await contractReviewer.goto(data.contract);
      await expect(contractReviewer.locator('#contract-monitoring')).toHaveAttribute('open','');
      const contractReturn=contractReviewer.locator(`form[action^="${data.returnContract}"]`);
      await contractReturn.locator('xpath=ancestor::details[1]').locator(':scope > summary').click();
      await contractReturn.locator('textarea').fill('Detalhar o serviço entregue.');
      await submit(contractReviewer,contractReturn);
      await inspector.reload();
      await expect(inspector.locator('#contract-monitoring')).toContainText('Detalhar o serviço entregue.');
      await expect(inspector.locator('#contract-monitoring')).toHaveAttribute('open','');
      results.mutations.push('pending contract record sent to independent reviewer and returned; five completed records preserved');

      const auditor=await create('auditor');
      await auditor.goto(data.assessments+'?assessments=pending');
      await expect(auditor.locator('main table tbody tr')).toHaveCount(2);
      await expect(auditor.locator('.assessment-user-roles')).toContainText(['Seu papel: Auditor','Seu papel: Auditor']);
      await expect(auditor.getByRole('link',{name:/^(Realizar teste de |Revisar avaliação de )/})).toHaveCount(0);
      await auditor.goto(data.campaign);
      await expect(auditor.locator('.assessment-user-roles')).toContainText(['Seu papel: Auditor','Seu papel: Auditor']);
      await expect(auditor.getByRole('link',{name:/^(Executar avaliação|Revisar avaliação)$/})).toHaveCount(0);
      expect([403,404]).toContain((await auditor.goto(data.control)).status());
      const denied=await post(auditor,data.control,{owner:'1',services:data.services[0]});
      expect([403,404]).toContain(denied.status());
      expect(await denied.text()).not.toContain('CSRF verification failed');
      const outsider=await create('outsider');
      expect([403,404]).toContain((await outsider.goto(data.instance)).status());
      results.roleChecks=true;

      const operator=await create('operator');
      await operator.goto(data.instance);
      await expect(operator.locator('#process-open-incidents')).toBeVisible();
      await expect(operator.locator('#process-resolved-incidents > summary')).toContainText('(5)');
      await expect(operator.locator('#process-resolved-incidents')).not.toHaveAttribute('open','');
      await expect(operator.locator('[data-bpm-status]')).toContainText('Modelo pronto');
      await capture(operator,'process-open-incident');
      const correction=operator.locator(`form[action^="${data.correct}"]`);
      await correction.locator('xpath=ancestor::details[1]').locator(':scope > summary').click();
      await capture(operator,'process-correction');
      await correction.locator('[name="name"]').fill('amount');
      await correction.locator('[name="value"]').fill('=20');
      await correction.locator('[name="reason"]').fill('Valor conferido no documento de origem.');
      await submit(operator,correction);
      await submit(operator,operator.locator(`form[action^="${data.retry}"]`));
      results.mutations.push('operator corrected amount and retried current incident through its visible controls');
    }
    expect(errors).toEqual([]);
    results.status='PASSED';
  } catch(error) {
    results.status='FAILED';
    for (const [index,context] of contexts.entries()) for (const page of context.pages()) {
      await page.screenshot({path:`/artifacts/failure-${data.phase}-${index}.png`,fullPage:true}).catch(()=>{});
      fs.writeFileSync(`/artifacts/failure-${data.phase}-${index}.yml`,await page.locator('main').ariaSnapshot().catch(()=>''));
    }
    throw error;
  } finally {
    fs.writeFileSync(`/artifacts/results-${data.phase}.json`,JSON.stringify(results,null,2));
    await Promise.all(contexts.map(c=>c.close()));
    await browser.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
