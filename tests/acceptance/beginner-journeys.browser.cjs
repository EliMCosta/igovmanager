const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

(async () => {
  const data = JSON.parse(fs.readFileSync(0, 'utf8'));
  const browser = await ({chromium, firefox, webkit})[data.engine].launch();
  const contexts = [];
  const results = { status: 'RUNNING', browser: data.engine, surfaces: [], mutations: [] };
  const pageErrors = [];
  const create = async (actor, options = {}) => {
    const context = await browser.newContext({baseURL: data.baseURL, locale:'pt-BR', reducedMotion:'reduce', ...options});
    contexts.push(context);
    await context.addCookies([{name:'sessionid', value:data.sessions[actor], url:data.baseURL}]);
    const page = await context.newPage();
    page.on('pageerror', error => pageErrors.push(error.message));
    page.on('dialog', dialog => dialog.accept());
    return page;
  };
  const capture = async (page, name) => {
    for (const width of [1440, 768, 390, 320]) {
      await page.setViewportSize({width, height: 960});
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      const audit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(audit.violations, `${name}/${width}`).toEqual([]);
      await page.evaluate(() => window.scrollTo(0,0));
      if ([1440,390].includes(width)) await page.screenshot({path:`/artifacts/${name}-${width}.png`, fullPage:true});
      results.surfaces.push({name, width, axeViolations: audit.violations.length});
    }
    await page.evaluate(() => document.documentElement.style.setProperty('font-size','200%','important'));
    await page.evaluate(() => window.scrollTo(0,0));
    await page.screenshot({path:`/artifacts/${name}-text200.png`, fullPage:true});
    await page.screenshot({path:`/artifacts/${name}-text200-viewport.png`});
    const overflow = await page.evaluate(() => [...document.querySelectorAll('body *')].filter(el => el.checkVisibility() && !el.closest('.sidebar') && (el.getBoundingClientRect().right > innerWidth + 1 || el.scrollWidth > el.clientWidth + 1) && el.getBoundingClientRect().width).map(el => ({tag:el.tagName, id:el.id, cls:el.className, text:el.textContent.slice(0,60), right:el.getBoundingClientRect().right, scrollWidth:el.scrollWidth, clientWidth:el.clientWidth})).slice(0,30));
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), {message:JSON.stringify(overflow)}).toBe(true);
    await page.evaluate(() => document.documentElement.style.removeProperty('font-size'));
  };
  try {
    const planner = await create('planner');
    await planner.goto(data.planning);
    await expect(planner.locator('html')).toHaveAttribute('lang','pt-br');
    await expect(planner.locator('#planning-next-task')).toContainText('ACAO-001');
    await expect(planner.locator('#group-annex')).not.toHaveAttribute('open','');
    await expect(planner.locator('#group-action')).toHaveAttribute('open','');
    await expect(planner.locator('#planning-need-destinations')).toHaveAttribute('open','');
    await capture(planner,'planning-pending');
    const pendingDetails = planner.locator('details:has(#planning-next-task)');
    if (await pendingDetails.count() && await pendingDetails.getAttribute('open') === null) {
      await pendingDetails.locator(':scope > summary').click();
    }
    const next = planner.locator('#planning-next-task a');
    const before = new URL(planner.url());
    const target = new URL(await next.getAttribute('href'), planner.url());
    await next.focus();
    if (before.pathname === target.pathname && before.search === target.search) {
      await planner.keyboard.press('Enter');
      await expect(planner).toHaveURL(url => url.hash === target.hash);
    } else {
      await Promise.all([planner.waitForNavigation(), planner.keyboard.press('Enter')]);
    }
    expect(new URL(planner.url()).searchParams.get('revision')).toBe(data.revision);
    if (await planner.locator(`#item-${data.action}`).getAttribute('open') === null) {
      await planner.locator(`#item-${data.action} > summary`).focus();
      await planner.keyboard.press('Enter');
    }
    await planner.locator(`#item-${data.action} a[href^="${data.editAction}"]`).click();
    await planner.locator('#id_execution_unit').selectOption(data.unit);
    await Promise.all([planner.waitForNavigation(), planner.locator('main form button.ui-button-primary[type="submit"]').last().click()]);
    await expect(planner.locator('#planning-need-destinations')).toHaveAttribute('open','');
    const destination = planner.locator(`#disposition-${data.need}`);
    await destination.selectOption('INCLUDED');
    await Promise.all([planner.waitForNavigation(), destination.locator('xpath=ancestor::form').getByRole('button').click()]);
    await expect(planner.locator('#planning-need-destinations')).not.toHaveAttribute('open','');
    await expect(planner.locator('#planning-next-task')).toHaveCount(0);
    expect(new URL(planner.url()).searchParams.get('revision')).toBe(data.revision);
    results.mutations.push('planning pending item corrected through edit form; inconsistent need destination corrected');
    // An anchor to an item inside a collapsed group opens every ancestor disclosure.
    await planner.goto(data.planning + '#group-tactical-objective');
    await expect(planner.locator('#group-tactical-objective')).toHaveAttribute('open','');
    const rowId = await planner.locator('#group-tactical-objective details.version-row').first().getAttribute('id');
    await planner.goto(data.planning + '#' + rowId);
    await expect(planner.locator('#group-tactical-objective')).toHaveAttribute('open','');
    await expect(planner.locator('#' + rowId)).toHaveAttribute('open','');

    const manager = await create('manager');
    await manager.goto(data.campaign);
    await expect(manager.getByRole('link',{name:'Avaliações pendentes (2)',exact:true})).toHaveAttribute('aria-current','page');
    await expect(manager.locator('tbody tr')).toHaveCount(2);
    const administration = manager.locator('header > details');
    await expect(administration).not.toHaveAttribute('open','');
    await administration.locator(':scope > summary').focus();
    await manager.keyboard.press('Enter');
    await expect(administration).toHaveAttribute('open','');
    await manager.keyboard.press('Enter');
    await expect(administration).not.toHaveAttribute('open','');
    await capture(manager,'campaign-pending');
    await expect(manager.getByRole('link',{name:/Minha vez/})).toHaveCount(0);
    await expect(manager.locator('.assessment-user-roles').first()).toContainText('Executor');
    const campaignShortcut = manager.getByRole('link',{name:'Ver avaliações da campanha',exact:true});
    const managerPanel = manager.locator('.workflow-next-action');
    await expect(managerPanel).toContainText('Bruno Governança');
    await expect(managerPanel.locator('.workflow-current-stage')).toHaveText('Executar');
    const documentStart = await manager.evaluate(() => performance.timeOrigin);
    await campaignShortcut.focus();
    await manager.keyboard.press('Enter');
    await expect(manager).toHaveURL(url => url.hash === '#campaign-assessments');
    await expect(manager.locator('#campaign-assessments')).toBeFocused();
    expect(await manager.evaluate(() => performance.timeOrigin)).toBe(documentStart);
    await manager.getByRole('link',{name:'Executar avaliação',exact:true}).click();
    await expect(manager).toHaveURL(new RegExp(data.execute));
    await manager.locator('#id_risks_search').press('ArrowDown');
    await expect(manager.locator('#id_risks_search')).toBeVisible();
    const riskField = manager.locator('[data-field-name="risks"]');
    const executionForm = manager.locator('form[data-track-unsaved]');
    const riskChoices = await riskField.locator('select').evaluate(select =>
      [...select.options].map(option => ({value:option.value, text:option.text, selected:option.selected})));
    await riskField.locator('input[type="search"]').fill('nenhuma-correspondencia');
    const widgetIssues = [];
    if (await executionForm.getAttribute('data-dirty') === 'true') widgetIssues.push('search alone marks assessment dirty');
    await expect(riskField.locator('[data-searchable-empty]')).toBeVisible();
    // HTMX replaces dependent option lists without an input/change event.
    await riskField.locator('select').evaluate((select, choices) => {
      select.replaceChildren(...choices.map(option => new Option(option.text, option.value, false, option.selected)));
      select.dispatchEvent(new CustomEvent('htmx:afterSwap', {bubbles:true, detail:{target:select, elt:select}}));
    }, riskChoices);
    await expect(riskField.locator('input[type="search"]')).toHaveValue('');
    if (await riskField.locator('[data-searchable-empty]').isVisible()) widgetIssues.push('empty-search status survives refreshed options');
    expect(widgetIssues).toEqual([]);
    await riskField.getByRole('combobox').press('ArrowDown');
    await riskField.locator(`.ts-dropdown [data-value="${data.risks.first}"]`).click();
    await expect(executionForm).toHaveAttribute('data-dirty','true');
    results.searchRefreshAndDirtyState = true;
    await manager.goto(data.campaign);
    await manager.getByRole('link',{name:'Todas as avaliações e histórico (4)',exact:true}).click();
    await expect(manager.locator('tbody tr')).toHaveCount(4);
    await capture(manager,'campaign-history');
    await campaignShortcut.click();
    await expect(manager.getByRole('link',{name:'Avaliações pendentes (2)',exact:true})).toHaveAttribute('aria-current','page');
    await expect(manager.locator('#campaign-assessments tbody tr')).toHaveCount(2);
    await expect(manager).toHaveURL(url => url.hash === '#campaign-assessments');

    const reviewer = await create('reviewer');
    await reviewer.goto(data.campaign + '?assessments=pending');
    await expect(reviewer.locator('tbody tr')).toHaveCount(2);
    const reviewerPanel = reviewer.locator('.workflow-next-action');
    await expect(reviewerPanel).toContainText('Carla Conformidade');
    await expect(reviewerPanel.locator('.workflow-current-stage')).toHaveText('Revisar');
    await Promise.all([reviewer.waitForNavigation(), reviewer.getByRole('link',{name:'Revisar avaliação',exact:true}).click()]);
    const returnForm = reviewer.locator(`form[action^="${data.returnURL}"]`);
    const returnDetails = returnForm.locator('xpath=ancestor::details[1]');
    if (await returnDetails.count() && await returnDetails.getAttribute('open') === null) {
      await returnDetails.locator(':scope > summary').click();
    }
    await returnForm.locator('textarea').fill('Detalhar a evidência de acesso.');
    await Promise.all([reviewer.waitForNavigation(), returnForm.getByRole('button').click()]);
    await expect(reviewer.locator('main')).toContainText('Detalhar a evidência de acesso.');
    await reviewer.goto(data.campaign + '?assessments=pending');
    await expect(reviewer.getByRole('link',{name:'Revisar avaliação',exact:true})).toHaveCount(0);
    await manager.goto(data.campaign + '?assessments=pending');
    await expect(manager.locator('tbody tr')).toHaveCount(2);
    results.mutations.push('independent reviewer returned assessment; executor receives next turn');

    await manager.goto(data.finding);
    await manager.locator('#finding-link-risks > summary').click();
    const search = manager.locator('#id_risks_search');
    const select = manager.locator('#id_risks');
    await search.press('ArrowDown');
    await expect(search).toBeVisible();
    await search.fill('protecao');
    await expect(manager.locator('[data-field-name="risks"] .ts-dropdown [data-selectable]'))
      .toHaveText(['R-PROTECAO — Proteção de dados']);
    for (const value of [data.risks.first, data.risks.second]) {
      const item = manager.locator(`[data-field-name="risks"] .ts-dropdown [data-value="${value}"]`);
      if (!await select.locator(`option[value="${value}"]`).evaluate(option => option.selected)) await item.click();
    }
    await search.fill('nenhum-resultado');
    await expect(select.locator('option:checked')).toHaveCount(2);
    await expect(manager.locator('[data-field-name="risks"] [data-searchable-empty]')).toBeVisible();
    await search.fill('R-ACESSO');
    await expect(select.locator('option:checked')).toHaveCount(2);
    await search.fill('');
    await expect(select.locator('option')).toHaveCount(2);
    await expect(select.locator(`option[value="${data.risks.closed}"]`)).toHaveCount(0);
    await expect(select.locator(`option[value="${data.risks.foreign}"]`)).toHaveCount(0);
    await capture(manager,'risk-search');
    expect(await select.evaluate(input => new FormData(input.form).getAll('risks')).then(values => values.sort()))
      .toEqual([data.risks.first, data.risks.second].sort());
    await Promise.all([manager.waitForNavigation(), manager.locator(`form[action^="${data.linkRisks}"] button[type="submit"], form[action^="${data.linkRisks}"] button`).last().click()]);
    await expect(manager.locator('#id_risks option:checked')).toHaveCount(2);
    results.mutations.push('risk search by code and accent-insensitive title; two links persisted');
    const managerCSRF = (await manager.context().cookies()).find(c => c.name === 'csrftoken');
    await manager.context().request.post(data.linkRisks, {
      headers:{'X-CSRFToken':managerCSRF.value,Referer:new URL(data.finding,data.baseURL).href},
      form:{risks:data.risks.foreign}
    });
    await manager.reload();
    await expect(manager.locator('#id_risks option:checked')).toHaveCount(2);
    results.forgedRiskRejected = true;

    const auditor = await create('auditor');
    await auditor.goto(data.campaign + '?assessments=pending');
    await expect(auditor.locator('.assessment-user-roles')).toContainText(['Seu papel: Auditor','Seu papel: Auditor']);
    await expect(auditor.locator(`a[href="${data.execute}"]`)).toHaveCount(0);
    const denied = await auditor.goto(data.execute);
    expect([403,404]).toContain(denied.status());
    await auditor.goto(data.finding);
    await expect(auditor.locator(`form[action^="${data.linkRisks}"]`)).toHaveCount(0);
    const csrf = (await auditor.context().cookies()).find(c => c.name === 'csrftoken');
    const rejection = await auditor.context().request.post(data.linkRisks,{headers:{'X-CSRFToken':csrf.value,Referer:new URL(data.finding,data.baseURL).href},form:{risks:data.risks.second}});
    expect([403,404]).toContain(rejection.status());
    expect(await rejection.text()).not.toContain('CSRF verification failed');
    const outsider = await create('outsider');
    expect([403,404]).toContain((await outsider.goto(data.campaign)).status());

    const fallback = await create('manager',{javaScriptEnabled:false});
    await fallback.goto(data.finding);
    await expect(fallback.locator('#id_risks_search')).not.toBeVisible();
    await fallback.locator('#finding-link-risks > summary').click();
    await fallback.locator('#id_risks').selectOption([data.risks.first,data.risks.second]);
    await Promise.all([fallback.waitForNavigation(), fallback.locator(`form[action^="${data.linkRisks}"] button`).last().click()]);
    await expect(fallback.locator('#id_risks option:checked')).toHaveCount(2);
    results.noJavaScriptFallback = true;
    expect(pageErrors).toEqual([]);
    results.status = 'PASSED';
  } catch (error) {
    results.status = 'FAILED';
    for (const [index, context] of contexts.entries()) {
      for (const page of context.pages()) {
        await page.screenshot({path:`/artifacts/failure-${index}.png`,fullPage:true}).catch(() => {});
        fs.writeFileSync(`/artifacts/failure-${index}.yml`, await page.locator('main').ariaSnapshot().catch(() => 'No main content'));
      }
    }
    throw error;
  } finally {
    fs.writeFileSync('/artifacts/results.json', JSON.stringify(results,null,2));
    await Promise.all(contexts.map(context => context.close()));
    await browser.close();
  }
})().catch(error => {console.error(error);process.exitCode=1;});
