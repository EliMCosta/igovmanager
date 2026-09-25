/* Driven by the isolated Django live-server test; all business writes use HTML forms. */
const { chromium, expect } = require('@playwright/test');
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'pt-BR' });
  await context.tracing.start({screenshots:true,snapshots:true,sources:true});
  const page = await context.newPage();
  page.setDefaultTimeout(30000);
  page.on('dialog', d => d.accept());
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  async function identity(which) {
    await context.clearCookies();
    await context.addCookies([{name: 'sessionid', value: data[which + 'Session'], url: data.base}]);
  }
  async function go(url) {
    const response = await page.goto(new URL(url, data.base).href);
    expect(response.status(), page.url()).toBe(200);
  }
  async function fields(values) {
    for (const [name, value] of Object.entries(values)) {
      const input = page.locator(`.form-panel form [name="${name}"]`).first();
      const tag = await input.evaluate(el => el.tagName);
      if (tag === 'SELECT') await input.selectOption(String(value));
      else await input.fill(String(value));
    }
  }
  async function save(values) {
    await fields(values);
    await expect(page.locator('.form-panel form :invalid')).toHaveCount(0);
    await Promise.all([
      page.waitForNavigation({waitUntil:'load'}),
      page.locator('.form-actions-sticky button[type="submit"]').click(),
    ]);
    await expect(page.locator('.error-summary')).toHaveCount(0);
    expect(await page.locator('body').innerText()).not.toContain('Server Error');
  }
  async function link(name) { await page.getByRole('link', {name, exact: true}).first().click(); }
  async function area(name) { await page.getByRole('navigation', {name:'Fases do planejamento'}).getByRole('link', {name,exact:true}).click(); }
  async function section(name) { await page.getByRole('navigation', {name:'Conteúdo do plano'}).getByRole('link', {name,exact:true}).click(); }
  async function decide() {
    const returnUrl = page.url();
    await identity('approver'); await go(returnUrl);
    await link('Registrar deliberação');
    await page.locator('[name="evidence"]').setInputFiles({name:'ata.pdf',mimeType:'application/pdf',buffer:Buffer.from(data.decisionPdf,'base64')});
    await save({outcome:'APPROVED', reference:'ATA-NAVEGADOR', decided_on:data.today, opinion:'Aprovado pelo colegiado após revisão.', evidence_url:''});
    const approvedUrl = page.url();
    await identity('manager'); await go(approvedUrl);
  }
  try {
    await identity('manager');
    if (data.stage === 'publication') {
      await go(data.historyUrl);
      await page.locator(`form[action*="/PLAN/${data.publicationPlan}/"] button`).click();
      await expect(page.getByRole('heading',{name:'Prévia pública',exact:true})).toBeVisible();
      const submission = page.locator('.workflow-action').filter({
        has: page.locator('form[action$="/send/"]'),
      });
      await submission.locator('summary').click();
      await submission.locator('select[name="reviewer"]').selectOption(data.approver);
      await submission.locator('form').getByRole('button').click();
      const publicationUrl = page.url();
      await identity('approver'); await go(publicationUrl);
      await page.getByRole('button',{name:'Aprovar e publicar',exact:true}).click();
      await expect(page.locator('body')).toContainText('Publicado');
      console.log(JSON.stringify({published:true}));
      return;
    }
    await go(data.createCycleUrl);
    await save({code:data.code,title:'Planejamento pelo navegador',scope:'INSTITUTIONAL',template:data.template,owner:data.manager,preparation_body:data.body,inventory_body:data.body,appraisal_body:data.body,final_body:data.body,monitoring_cadence:'QUARTERLY'});
    const cycleUrl = page.url().split('?')[0];
    if (data.mode === 'CONSOLIDATED') {
      await go(new URL(cycleUrl).pathname + 'edit/');
      await save({plan_organization:'CONSOLIDATED'});
    }
    await link('Iniciar preparação');
    await save({methodology:'Oficinas participativas',organizational_strategies:'Serviços disponíveis',work_plan:'Preparar, priorizar e executar',work_start:data.today,work_end:data.review});
    await link('Selecionar documento'); await save({document_revision:data.source,visibility:'PUBLIC'});
    await link('Adicionar princípios e diretrizes'); await save({code:'VALOR',title:'Valor público',description:'Priorizar benefícios institucionais',visibility:'PUBLIC'});
    await page.locator('#recorder-work').selectOption(data.approver);
    await page.getByRole('button',{name:'Submeter plano de trabalho',exact:true}).click();
    await decide();
    await area('Necessidades'); await link('Criar campanha');
    await save({title:'Coleta participativa',instructions:'Descreva o benefício esperado',starts_on:data.today,ends_on:data.collectionEnd});
    await page.getByRole('button',{name:'Abrir coleta',exact:true}).click();
    await link('Nova necessidade');
    await save({code:'NEC-BROWSER',unit:data.unit,category:'SERVICE',title:'Disponibilidade dos serviços',description:'Reduzir interrupções',justification:'Serviços essenciais à população',expected_outcome:'Maior disponibilidade',visibility:'PUBLIC'});
    await page.locator('summary').filter({hasText:'NEC-BROWSER'}).click();
    await page.getByRole('button',{name:'Enviar necessidade',exact:true}).click();
    await page.locator('summary').filter({hasText:'NEC-BROWSER'}).click();
    await link('Vincular objetivo organizacional');
    await save({institutional_objective_version:data.oei,rationale:'Contribuir para a continuidade institucional',visibility:'PUBLIC'});
    await page.locator('summary').filter({hasText:'NEC-BROWSER'}).click();
    await page.getByRole('button',{name:'Aceitar no inventário',exact:true}).click();
    await link('Adicionar critério');await save({code:'VALOR',name:'Valor público',description:'Benefício institucional',weight:'100',visibility:'PUBLIC'});
    await page.getByRole('button',{name:'Encerrar coleta',exact:true}).click();
    await page.locator('summary').filter({hasText:'NEC-BROWSER'}).click();
    await page.locator('[name="score_VALOR"]').fill('5');
    await page.getByRole('button',{name:'Salvar pontuação',exact:true}).click();
    await page.getByRole('button',{name:'Consolidar inventário e classificação',exact:true}).click();
    await page.locator('#recorder-inventory').selectOption(data.approver);
    await page.getByRole('button',{name:'Submeter inventário',exact:true}).click();
    await decide();
    async function newRevision(kind) {
      if (kind === 'PDTI') await page.locator('main a[href*="/management/planning/plans/"]').first().click();
      await area('Visão geral');
      const card = page.locator('section.panel').filter({has:page.getByRole('heading',{name:kind === 'PETI' ? data.code+'-STRAT' : kind === 'PDTI' ? data.code+'-TACT' : data.code+'-STRAT-TACT',exact:true})});
      await card.getByRole('link',{name:'Revisar este plano',exact:true}).click();
      if (kind === 'PDTI') await page.locator('[name="strategic_plan_revision"]').selectOption({index:1});
      await save({start_date:data.today,end_date:data.end,next_review:data.review,presentation:'Plano orientado a resultados',introduction:'Estratégia e execução integradas',narrative_visibility:'PUBLIC',no_personnel_reason:kind==='PETI'?'':'Equipe existente suficiente',no_budget_reason:kind==='PETI'?'':'Recursos existentes suficientes'});
      const returnUrl = page.url();
      await page.locator('a[href*="/assurance/"]').click();
      await page.locator('a[href*="/authority/"]').click();
      await save({body:data.body});
      await go(returnUrl);
    }
    await newRevision(data.mode === 'SEPARATE' ? 'PETI' : 'CONSOLIDATED');
    await link('Novo objetivo estratégico de TI');
    await save({new_code:data.code+'-OBJ',title:'Elevar a disponibilidade',description:'Reduzir interrupções',target_description:'Disponibilidade de 99,9%',owner:data.manager,visibility:'PUBLIC'});
    await page.locator('summary').filter({hasText:data.code+'-OBJ'}).click();
    await link('Vincular objetivo organizacional'); await save({institutional_objective_version:data.oei,contribution:'Transformar continuidade em disponibilidade mensurável',visibility:'PUBLIC'});
    await link('Adicionar indicador');
    await page.locator('[name="objective"]').selectOption({index:1});
    await save({indicator:data.indicator,baseline_value:'99',target_value:'99.9',target_date:data.end,visibility:'PUBLIC'});
    if(data.mode === 'SEPARATE') {
      await section('Metas e ações');
      await link('Adicionar metas');await page.locator('[name="strategic_objective"]').selectOption({index:1});
      await save({code:'MACRO-META',title:'Sustentar disponibilidade',description:'Capacidade institucional',target_description:'Disponibilidade mantida',target_date:data.end,owner:data.manager,visibility:'PUBLIC'});
      await link('Adicionar ações');await page.locator('[name="goal"]').selectOption({index:1});
      await page.locator('[name="needs"]').selectOption({index:0});
      await save({execution_unit:data.unit,code:'MACRO',title:'Continuidade dos serviços',description:'Sustentar capacidade',owner:data.manager,planned_start:data.today,planned_end:data.end,monitoring_method:'Revisão trimestral pelo responsável com medições aprovadas.',preliminary_analysis:'Avaliar recursos existentes antes de investir.',visibility:'PUBLIC'});
      await section('Recursos e riscos');await link('Adicionar orçamento');
      await page.locator('[name="action"]').selectOption({index:1});
      await save({fiscal_year:data.today.slice(0,4),category:'Continuidade',planned_amount:'100000',visibility:'PUBLIC'});
      await section('Revisar e submeter');await page.locator('#recorder-plan').selectOption(data.approver);await page.getByRole('button',{name:'Submeter minuta',exact:true}).click();await decide();await decide();
      await newRevision('PDTI');
    }
    await section('Metas e ações');
    await page.locator('[name="state"]').selectOption('INCLUDED');await page.getByRole('button',{name:'Salvar decisão',exact:true}).click();
    await link('Adicionar metas');await page.locator('[name="strategic_objective"]').selectOption({index:1});
    await page.locator('[name="indicator_commitments"]').selectOption({index:0});
    await save({code:'META-BROWSER',title:'Disponibilidade ampliada',description:'Resultados mensuráveis',target_description:'99,9%',target_date:data.end,owner:data.manager,visibility:'PUBLIC'});
    await link('Adicionar ações');
    await page.locator('[name="goal"]').selectOption({index:1});
    await page.locator('[name="needs"]').selectOption({index:0});
    if(data.mode === 'SEPARATE') await page.locator('[name="strategic_action"]').selectOption({index:1});
    await save({execution_unit:data.unit,code:'ACAO-BROWSER',title:'Implantar redundância',description:'Avaliar a redundância existente e acompanhar sua suficiência antes de investir.',owner:data.manager,planned_start:data.today,planned_end:data.end,estimated_person_days:'2',monitoring_method:'Responsável avalia disponibilidade trimestralmente com medições aprovadas.',handover_requirements:'Aceite do responsável, suporte e documentação de operação.',visibility:'PUBLIC'});
    const actionUrl = page.url();
    await page.locator('a[href*="/assurance/"]').click();
    const assuranceUrl = page.url();
    const revisionId = new URL(assuranceUrl).pathname.split('/').at(-3);
    await go('/manage/management/planning/content/resource-envelope/'+revisionId+'/create/');
    await save({unit:data.unit,fiscal_year:data.today.slice(0,4),available_budget:'100000',available_person_days:'100',operating_person_days:'20',assumptions:'Capacidade confirmada, com reserva para operação.',visibility:'PUBLIC'});
    await go(assuranceUrl);await page.locator('a[href$="/assessments/create/"]').click();
    const assessmentUrl = page.url();
    const demandId = await page.locator('[name="demand"] option').filter({hasText:'Disponibilidade dos serviços'}).first().getAttribute('value');
    await go('/manage/management/planning/value/options/create/?need='+demandId);
    await save({title:'Manter solução atual sob avaliação',approach:'NO_CHANGE',description:'Acompanhar disponibilidade existente neste ciclo.',expected_benefit:'Disponibilidade sustentada',risks:'Acompanhar falhas e revisar a decisão se necessário.',person_days:'2',assumptions:'Recursos e direitos existentes confirmados.'});
    await go(assessmentUrl);
    await page.locator('[name="option"]').selectOption({label:'Manter solução atual sob avaliação'});
    await fields({demand:demandId,requirements:'Manter disponibilidade e avaliar os resultados trimestralmente.',catalog_analysis:'Catálogo e iniciativas existentes analisados; nenhuma nova compra necessária.',conclusion:'GAP',comparison_years:'1'});
    for(const name of await page.locator('textarea[name$="_conclusion"],textarea[name$="_evidence"]').evaluateAll(nodes=>nodes.map(n=>n.name))) {
      const input = page.locator(`[name="${name}"]`);
      const disclosure = input.locator('xpath=ancestor::details[1]');
      if(await disclosure.count()) await disclosure.evaluate(el=>{el.open=true;});
      await input.fill(name.endsWith('_evidence')?'Evidência da oficina, inventário e medições do serviço.':'Alternativa examinada; manter situação atual com acompanhamento neste ciclo.');
    }
    await save({});
    await page.locator('form[action$="/consolidate/"] button').click();
    await expect(page.locator('.ui-alert-danger')).toHaveCount(0);
    await go(actionUrl);
    await section('Recursos e riscos');await link('Adicionar riscos');
    await save({code:'RISCO-BROWSER',title:'Atraso na entrega',description:'Risco à disponibilidade',probability:'2',impact:'3',response:'MITIGATE',treatment:'Acompanhar entregas',risk_register_justification:'Risco restrito ao cronograma, abaixo dos limites de escalada; acompanhado neste plano.',owner:data.manager,due_date:data.end,visibility:'PUBLIC'});
    await link('Adicionar fatores críticos de sucesso');await save({title:'Apoio da gestão',description:'Decisões tempestivas',visibility:'PUBLIC'});
    await section('Revisar e submeter');await expect(page.locator('body')).toContainText('Conteúdo pronto para submissão');
    await page.locator('#recorder-plan').selectOption(data.approver);await page.getByRole('button',{name:'Submeter minuta',exact:true}).click();await decide();await decide();
    await area('Plano');await section('Metas e ações');await page.locator('#group-action summary').first().click();await link('Projetos e execução');await link('Criar projeto a partir da ação');await save({code:data.code+'-PROJ'});
    await expect(page.getByRole('heading',{name:'Vínculos com o planejamento de TIC'})).toBeVisible();
    await page.getByRole('link',{name:'ACAO-BROWSER — Implantar redundância',exact:true}).click();
    await area('Acompanhamento');await page.locator('a.version-row').first().click();
    const periodUrl = page.url();
    for(const name of ['Objetivos','Ações','Indicadores']) {
      await go(periodUrl);
      const panel = page.locator('section.panel').filter({has:page.getByRole('heading',{name,exact:true})});
      if(!(await panel.getByRole('link',{name:'Atualizar',exact:true}).count())) continue;
      await panel.getByRole('link',{name:'Atualizar',exact:true}).first().click();
      if(name==='Indicadores') await save({actual_value:'99.9',narrative:'Valor apurado no período'});
      else {await page.locator('[name="status"]').selectOption({index:1});await save({progress_percent:'40',narrative:'Execução confirmada pela equipe'});}
    }
    await go(periodUrl);await page.locator('#recorder-monitoring').selectOption(data.approver);await page.getByRole('button',{name:'Fechar período e submeter',exact:true}).click();await decide();
    await expect(page.locator('body')).toContainText('resultados aprovados');
    await link('Voltar ao plano');await area('Plano');await section('Metas e ações');
    await page.screenshot({path:'/artifacts/'+data.mode+'-desktop.png',fullPage:true,animations:'disabled'});
    await page.setViewportSize({width:768,height:1000});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth)).toBe(false);
    await page.screenshot({path:'/artifacts/'+data.mode+'-tablet.png',fullPage:true,animations:'disabled'});
    await page.setViewportSize({width:390,height:844});
    await expect(page.getByLabel('Fase do planejamento')).toBeVisible();
    await Promise.all([
      page.waitForURL(/tab=overview/, {waitUntil:'load'}),
      page.getByLabel('Fase do planejamento').selectOption('overview'),
    ]);
    await Promise.all([
      page.waitForURL(/tab=plan/, {waitUntil:'load'}),
      page.getByLabel('Fase do planejamento').selectOption('plan'),
    ]);
    await section('Metas e ações');
    const overflow = await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth);
    expect(overflow,'A tela deve caber na largura do celular').toBe(false);
    await page.screenshot({path:'/artifacts/'+data.mode+'-mobile.png',fullPage:true,animations:'disabled'});
    await go(data.mobileEditUrl);
    await save({description:"Execução detalhada na tela pequena."});
    await page.locator("#group-action summary").first().click();
    await expect(page.locator("#group-action")).toContainText("Execução detalhada na tela pequena.");
    expect(errors).toEqual([]);
    console.log(JSON.stringify({cycleUrl,mode:data.mode}));
  } catch(e) {
    await context.tracing.stop({path:'/artifacts/'+data.mode+'-trace.zip'});
    await page.screenshot({path:'/artifacts/'+data.mode+'-failure.png',fullPage:true,animations:'disabled'});
    console.error(page.url());console.error((await page.locator('main').innerText()).slice(-7000));throw e;
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
