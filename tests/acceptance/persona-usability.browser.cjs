const fs = require('node:fs');
const path = require('node:path');
const { chromium, firefox, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const {checkPageHelp} = require('./interface-clarity.browser.cjs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const engine = {chromium, firefox}[process.env.PERSONA_BROWSER || 'chromium'];
  if (!engine) throw new Error('Unsupported persona browser');
  const browser = await engine.launch();
  const findings = [];
  const errors = [];
  const create = async actor => {
    const context = await browser.newContext({baseURL:data.base, locale:'pt-BR', reducedMotion:'reduce', viewport:{width:1440,height:1000}});
    if (actor) await context.addCookies([{name:'sessionid',value:data.sessions[actor],url:data.base}]);
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    page.setDefaultNavigationTimeout(45000);
    page.on('pageerror', error => errors.push(error.message));
    page.on('dialog', dialog => dialog.accept());
    await page.route('**/static/**', route => {
      const file = path.resolve('static',new URL(route.request().url()).pathname.slice('/static/'.length));
      if (!file.startsWith(path.resolve('static')+path.sep) || !fs.existsSync(file)) return route.abort();
      const types = {'.css':'text/css','.js':'text/javascript','.svg':'image/svg+xml','.woff2':'font/woff2'};
      return route.fulfill({body:fs.readFileSync(file),contentType:types[path.extname(file)]||'application/octet-stream'});
    });
    return page;
  };
  const capture = async (page,name) => {
    for (const width of [1440,390,320]) {
      await page.setViewportSize({width,height:1000});
      await page.evaluate(()=>window.scrollTo(0,0));
      await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
      const audit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(audit.violations,`${name}/${width}`).toEqual([]);
      await page.screenshot({path:path.join(data.artifacts,`${name}-${width}.png`),fullPage:true});
      const help = await page.locator('#page-help').count() ? await checkPageHelp(page) : {};
      findings.push({name,width,axe:0,...help});
    }
    await page.setViewportSize({width:390,height:1000});
    await page.evaluate(()=>document.documentElement.style.setProperty('font-size','200%','important'));
    await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
    await page.screenshot({path:path.join(data.artifacts,`${name}-text200.png`),fullPage:true});
    if (await page.locator('#page-help').count()) await checkPageHelp(page);
    await page.evaluate(()=>document.documentElement.style.removeProperty('font-size'));
    findings.push({name,width:390,textSize:'200%',horizontalOverflow:false});
    await page.setViewportSize({width:1440,height:1000});
  };
  const submit = async (page,button) => Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),button.click()]);
  const expectGeneratedLabel = async (cell,label) => {
    await expect(cell).toHaveAttribute('data-label',label);
    // Firefox serializes attr() itself, while Chromium returns its resolved text.
    const content = await cell.evaluate(el => getComputedStyle(el,'::before').content);
    expect([JSON.stringify(label),'attr(data-label)'],label).toContain(content);
  };
  try {
    if (data.phase === 'export') {
      const page = await create('finance');
      await page.goto(data.export);
      await expect(page.locator('main')).toContainText('Registros exportados');
      await expect(page.locator('main')).toContainText('Ativo');
      await capture(page,'export-ready');
      const download = page.waitForEvent('download');
      await page.getByRole('link',{name:/Baixar/}).click();
      const file = await download;
      await file.saveAs(path.join(data.artifacts,'contracts.csv'));
    } else {
      const editor = await create('editor');
      await editor.goto(data.publication);
      await expect(editor.getByRole('link',{name:'Abrir registro de origem',exact:true})).toHaveCount(0);
      await editor.getByRole('link',{name:'Solicitar correção da origem',exact:true}).click();
      await editor.locator('#id_description').fill('Corrigir horário de atendimento para 8h às 18h.');
      await editor.locator('#id_assignee').selectOption(data.custodian);
      await submit(editor,editor.getByRole('button',{name:'Solicitar correção da origem',exact:true}));
      const correction = new URL(editor.url()).pathname;
      await capture(editor,'editorial-request');
      await editor.setViewportSize({width:390,height:1000});
      const publicationMenu = editor.locator('.module-navigation-mobile');
      const publicationSummary = publicationMenu.locator('summary');
      await expect(publicationSummary).toHaveText('Publicações');
      await publicationSummary.focus();
      await editor.keyboard.press('Enter');
      await expect(publicationMenu).toHaveAttribute('open','');
      await editor.keyboard.press('Enter');
      await expect(publicationMenu).not.toHaveAttribute('open','');
      await expect(publicationSummary).toBeFocused();
      await editor.setViewportSize({width:1440,height:1000});
      const custodian = await create('custodian');
      await custodian.goto(correction);
      await expect(custodian.getByRole('link',{name:'Abrir publicação',exact:true})).toHaveCount(0);
      await custodian.getByRole('link',{name:'Abrir registro de origem',exact:true}).click();
      await custodian.goto(data.editSource);
      const sourceSection = await custodian.locator('#id_service_hours').evaluate(field => field.closest('.form-section').querySelector('h2, summary').id);
      await custodian.locator(`[data-form-sections-nav] a[href="#${sourceSection}"]`).click();
      await custodian.locator('#id_service_hours').fill('Segunda a sexta, 8h às 18h');
      await submit(custodian,custodian.locator('form[data-track-unsaved] button[type=submit]').last());
      await custodian.goto(correction);
      await custodian.locator('#correction-response').fill('Horário atualizado na origem.');
      await submit(custodian,custodian.getByRole('button',{name:'Enviar resposta',exact:true}));
      await capture(custodian,'editorial-response');
      await editor.goto(data.publication);
      await submit(editor,editor.getByRole('button',{name:'Atualizar rascunho',exact:true}));
      await editor.goto(correction);
      await submit(editor,editor.getByRole('button',{name:'Confirmar atendimento',exact:true}));
      await expect(editor.locator('main')).toContainText('Encerrada');
      const outsider = await create('outsider');
      expect((await outsider.goto(correction)).status()).toBe(403);
      const assessor = await create('assessor');
      await assessor.goto(data.execute);
      await expect(assessor.getByRole('heading',{name:'Pendências da última gravação',exact:true})).toBeVisible();
      await expect(assessor.locator('[data-saved-checks-notice]')).toBeHidden();
      await assessor.locator('input[name=actual_maturity][value="2"]').check();
      await expect(assessor.locator('[data-saved-checks-notice]')).toBeVisible();
      await assessor.locator('#id_result').selectOption('NONCONFORMING');
      await assessor.locator('#id_justification').fill('Os testes demonstraram necessidade de correção.');
      for (const select of await assessor.locator('select[name$="-result"]').all()) await select.selectOption('FAIL');
      const risks = assessor.locator('[data-field-name="risks"]');
      await risks.getByRole('combobox').press('ArrowDown');
      await risks.locator(`.ts-dropdown [data-value="${data.risk}"]`).click();
      await capture(assessor,'assessment-saved-feedback');
      await submit(assessor,assessor.locator('button[name=intent][value=submit]'));
      const reviewer = await create('reviewer');
      await reviewer.goto(data.assessment);
      let form = reviewer.locator(`form[action^="${data.returnAssessment}"]`);
      const returnDetails = form.locator('xpath=ancestor::details[1]');
      if (await returnDetails.count() && await returnDetails.getAttribute('open') === null) {
        await returnDetails.locator(':scope > summary').click();
      }
      await form.locator('textarea').fill('Detalhar a correção proposta.');
      await submit(reviewer,form.getByRole('button').first());
      await assessor.goto(data.execute);
      await expect(assessor.locator('main')).toContainText('Detalhar a correção proposta.');
      await assessor.locator('#id_justification').fill('Correção proposta: revisar acessos e obter aceite formal.');
      await assessor.locator('button[name=intent][value=submit]:not([data-confirm-resubmit])').click();
      await submit(assessor,assessor.locator('button[data-confirm-resubmit]'));
      await reviewer.goto(data.assessment);
      form = reviewer.locator(`form[action^="${data.approveAssessment}"]`);
      if (await form.locator('textarea[name=notes]').count()) await form.locator('textarea[name=notes]').fill('Correção conferida.');
      await submit(reviewer,form.getByRole('button').first());
      await reviewer.goto(data.tasks);
      await expect(reviewer.getByRole('link',{name:'Mesmo trabalho em Tarefas',exact:true}).first()).toBeVisible();
      await expect(reviewer.getByRole('link',{name:'Mesmo trabalho em Decisões',exact:true}).first()).toBeVisible();
      await capture(reviewer,'decisions-and-tasks');
      await reviewer.goto(data.dashboard);
      await expect(reviewer.getByRole('heading',{name:'Cobertura de avaliações aprovadas',exact:true})).toBeVisible();
      await capture(reviewer,'assessment-coverage');
      for (const width of [1440,1024,768,390,320]) {
        await reviewer.setViewportSize({width,height:1000});
        const workGrid = reviewer.locator('#dashboard-my-evaluations-heading')
          .locator('xpath=ancestor::div[contains(@class,"grid-cols-1")][1]');
        const chart = reviewer.locator('#compliance-chart-title').locator('xpath=ancestor::section[1]');
        expect((await chart.boundingBox()).y - ((await workGrid.boundingBox()).y + (await workGrid.boundingBox()).height),
          `space between work and coverage at ${width}`).toBeGreaterThanOrEqual(15);
        if (width < 768) {
          await expect(reviewer.locator('.module-navigation-mobile summary')).toHaveText('Conformidade: Visão geral');
          const values = reviewer.locator('table[aria-labelledby="dashboard-rcm-dsr-heading"] tbody tr').first().locator('td[data-label]');
          expect(await values.count()).toBe(6);
          const labels = ['Avaliada','Conforme','Parcial','Não conforme','N/A'];
          for (let index=0; index<labels.length; index++) await expectGeneratedLabel(values.nth(index+1),labels[index]);
        }
      }
      await reviewer.setViewportSize({width:390,height:1000});
      await reviewer.evaluate(() => document.documentElement.setAttribute('data-theme','dark'));
      const darkAudit = await new AxeBuilder({page:reviewer})
        .include('table[aria-labelledby="dashboard-rcm-dsr-heading"]')
        .withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
      expect(darkAudit.violations,'dark compliance result cards').toEqual([]);
      await reviewer.evaluate(() => document.documentElement.setAttribute('data-theme','light'));
      const inspector = await create('inspector');
      await inspector.goto(data.contract);
      const pending = inspector.locator('.workflow-next-action');
      await expect(pending).toContainText('Incluir o aceite formal da área usuária');
      await pending.getByRole('link',{name:'Corrigir acompanhamento devolvido',exact:true}).click();
      await expect(inspector.locator('textarea[name=summary]')).toHaveValue('Acompanhamento mensal');
      await inspector.goto(data.contract);
      await capture(inspector,'contract-next-action');
      const monitoring = inspector.locator('#contract-monitoring');
      const monitoringTable = monitoring.locator('.contract-monitoring-table').first();
      for (const label of ['Preparado por','Recomendação']) {
        const header = monitoringTable.getByRole('columnheader',{name:label,exact:true});
        expect(await header.evaluate(el => getComputedStyle(el).overflowWrap),label).toBe('normal');
      }
      await inspector.setViewportSize({width:390,height:1000});
      const monitoringRow = monitoringTable.locator('tbody tr:not(.workflow-note-row)').first();
      for (const label of ['Preparado por','Recomendação']) {
        const labelled = monitoringRow.locator(`td[data-label="${label}"]`);
        await expect(labelled).toHaveCount(1);
        await expectGeneratedLabel(labelled,label);
      }
      const send = monitoringRow.locator('.workflow-action > summary').filter({hasText:'Enviar para revisão'});
      await send.focus();
      await inspector.keyboard.press('Enter');
      await expect(send.locator('..')).toHaveAttribute('open','');
      await inspector.keyboard.press('Escape');
      await expect(send.locator('..')).not.toHaveAttribute('open','');
      await expect(send).toBeFocused();
      const manager = await create('project_manager');
      await manager.goto(data.tasks);
      await expect(manager.locator('main').getByRole('link',{name:'Projetos',exact:true})).toBeVisible();
      const search = manager.locator('[data-dialog-open="command-palette"]');
      await search.focus(); await manager.keyboard.press('Enter');
      await manager.locator('#command-palette-input').fill(data.projectCode);
      await expect(manager.getByRole('option',{name:new RegExp(data.projectCode)}).first()).toBeVisible();
      await manager.keyboard.press('Escape'); await expect(search).toBeFocused();
      await capture(manager,'manager-empty-inbox');
      await assessor.goto(data.help);
      await expect(assessor.locator('main')).toContainText('Riscos e conformidade → Riscos');
      const citizen = await create();
      await citizen.goto(data.publicService);
      await citizen.setViewportSize({width:390,height:844});
      const request = citizen.getByRole('link',{name:'Solicitar serviço',exact:true}).first();
      expect((await request.boundingBox()).y).toBeLessThan(844);
      await expect(citizen.locator('main')).toContainText('Segunda a sexta, 9h às 17h');
      await capture(citizen,'public-service');
      const finance = await create('finance');
      await finance.goto(`${data.contracts}?scope_unit=${data.scope}&scope_mode=own&scope_content=local`);
      const original = finance.url();
      await finance.locator('form[data-filter-manual] input[name=q]').fill(data.contractSearch);
      expect(finance.url()).toBe(original);
      const apply = finance.locator('form[data-filter-manual]').getByRole('button',{name:'Aplicar filtros',exact:true});
      await expect(apply).toBeVisible();
      await apply.focus();
      await Promise.all([finance.waitForNavigation(),finance.keyboard.press('Enter')]);
      expect(new URL(finance.url()).searchParams.get('q')).toBe(data.contractSearch);
      expect(new URL(finance.url()).searchParams.get('scope_unit')).toBe(data.scope);
      expect(new URL(finance.url()).searchParams.has('page')).toBe(false);
      await finance.locator('[aria-controls=contract-export-menu]').click();
      await submit(finance,finance.getByRole('button',{name:'Exportar resultados filtrados (CSV)',exact:true}));
      await expect(finance.locator('main')).toContainText('Seleção exportada');
      const noScriptContext = await browser.newContext({baseURL:data.base, javaScriptEnabled:false});
      await noScriptContext.addCookies([{name:'sessionid',value:data.sessions.inspector,url:data.base}]);
      const noScript = await noScriptContext.newPage();
      await noScript.goto(data.contract);
      const guide = noScript.locator('[data-dialog-open="page-help"]');
      const destination = new URL(await guide.getAttribute('href'),data.base);
      await Promise.all([noScript.waitForNavigation(),guide.click()]);
      expect(new URL(noScript.url()).pathname).toBe(destination.pathname);
      expect(new URL(noScript.url()).hash).toBe(destination.hash);
      await expect(noScript.locator('h1')).toBeVisible();
      findings.push({name:'help-without-scripts',fallbackGuide:true,scopePreserved:new URL(noScript.url()).searchParams.get('scope_unit')===destination.searchParams.get('scope_unit')});
      await noScriptContext.close();
    }
    expect(errors).toEqual([]);
    fs.writeFileSync(path.join(data.artifacts,`${data.phase}-results.json`),JSON.stringify({status:'PASSED',surfaces:findings,consoleErrors:errors},null,2));
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1);});
