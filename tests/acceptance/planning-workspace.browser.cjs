/* Driven by the isolated Django live-server test; all business writes use HTML forms. */
const { chromium, expect } = require('@playwright/test');
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'en-US' });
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
  // Sectioned forms show one section at a time; open it through its menu like a user.
  async function reveal(input) {
    const sectionId = await input.evaluate(el => {
      const s = el.closest('.form-section');
      if (s?.tagName === 'DETAILS' && !s.hidden) s.open = true;
      return s?.hidden ? s.querySelector('h2[id],summary[id]')?.id : null;
    });
    if (sectionId) await page.locator(`[data-form-sections-nav] a[href="#${sectionId}"]`).click();
    return input;
  }
  // Searchable pickers hide the native select and mirror its value.
  async function pick(name, option) {
    await (await reveal(page.locator(`[name="${name}"]`).first())).selectOption(option, {force: true});
  }
  async function fields(values) {
    for (const [name, value] of Object.entries(values)) {
      const input = await reveal(page.locator(`.form-panel form [name="${name}"]`).first());
      const tag = await input.evaluate(el => el.tagName);
      if (tag === 'SELECT') await input.selectOption(String(value), {force: true});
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
  async function follow(locator) {
    const ancestors = locator.locator('xpath=ancestor::details');
    for (let index = 0; index < await ancestors.count(); index++) {
      const disclosure = ancestors.nth(index);
      if (!await disclosure.evaluate(node => node.open)) await disclosure.locator(':scope > summary').click();
    }
    await Promise.all([page.waitForNavigation(), locator.click()]);
  }
  async function link(name) { await follow(page.getByRole('link', {name, exact: true, includeHidden: true}).first()); }
  async function action(name) { await Promise.all([page.waitForNavigation(), page.getByRole('button', {name, exact: true}).click()]); }
  // Cycle-level actions live in the header's overflow menu.
  async function cycleAction(name) { await page.getByRole('button', {name:'Cycle actions', exact:true}).click(); await link(name); }
  async function area(name) { await follow(page.getByRole('navigation', {name:'Planning phases'}).getByRole('link', {name,exact:true})); }
  async function section(name) {
    const select = page.locator('#planning-section');
    if (await select.isVisible()) {
      await select.selectOption({label: name});
      await Promise.all([
        page.waitForNavigation({waitUntil: 'load'}),
        select.locator('xpath=ancestor::form[1]').getByRole('button', {name: 'Open', exact: true}).click(),
      ]);
      return;
    }
    await follow(page.getByRole('navigation', {name:'Content of the plan'}).getByRole('link', {name,exact:true}));
  }
  // Gate submissions must finish before decide() swaps the session to the approver.
  async function submit(recorder, button) {
    await page.locator(recorder).selectOption(data.approver, {force: true});
    await Promise.all([
      page.waitForNavigation({waitUntil:'load'}),
      page.getByRole('button',{name:button,exact:true}).click(),
    ]);
    expect(await page.locator('[data-error-message]').allInnerTexts()).toEqual([]);
  }
  async function decide() {
    const returnUrl = page.url();
    await identity('approver'); await go(returnUrl);
    await link('Register deliberation');
    await page.locator('[name="evidence"]').setInputFiles({name:'ata.pdf',mimeType:'application/pdf',buffer:Buffer.from(data.decisionPdf,'base64')});
    await save({outcome:'APPROVED', reference:'ATA-NAVEGADOR', decided_on:data.today, opinion:'Approved by the board after review.', evidence_url:''});
    const approvedUrl = page.url();
    await identity('manager'); await go(approvedUrl);
  }
  try {
    await identity('manager');
    if (data.stage === 'publication') {
      await go(data.historyUrl);
      await Promise.all([
        page.waitForNavigation(),
        page.locator(`form[action*="/PLAN/${data.publicationPlan}/"] button`).click(),
      ]);
      await expect(page.getByRole('heading',{name:'Public preview',exact:true})).toBeVisible();
      const submission = page.locator('.workflow-action').filter({
        has: page.locator('form[action*="/send/"]'),
      });
      await submission.locator('summary').click();
      await submission.locator('select[name="reviewer"]').selectOption(data.approver);
      await Promise.all([page.waitForNavigation(), submission.locator('form').getByRole('button').click()]);
      const publicationUrl = page.url();
      await identity('approver'); await go(publicationUrl);
      await action('Approve and publish');
      await expect(page.locator('main .detail-header-meta .ui-badge')).toHaveText('Published');
      console.log(JSON.stringify({published:true}));
      return;
    }
    // Stage 'plan' approves the plan; the Python test then records ledger entries before 'monitoring'.
    let cycleUrl = data.cycleUrl;
    if (data.stage !== 'monitoring') {
      await go(data.createCycleUrl);
      await save({code:data.code,title:'Browser-driven planning',scope:'INSTITUTIONAL',template:data.template,owner:data.manager,preparation_body:data.body,inventory_body:data.body,appraisal_body:data.body,final_body:data.body,monitoring_cadence:'QUARTERLY'});
      cycleUrl = page.url().split('?')[0];
      if (data.mode === 'CONSOLIDATED') {
        await go(await page.locator('a[href*="/planning/cycles/"][href*="/edit/"]').first().getAttribute('href'));
        await save({plan_organization:'CONSOLIDATED'});
      }
      await link('Start preparation');
      await save({ict_mission:'Enable the institutional objectives',ict_vision:'Be a benchmark in digital government',methodology:'Participatory workshops',organizational_strategies:'Available services',work_plan:'Prepare, prioritize and execute',work_start:data.today,work_end:data.review});
      await link('Select document'); await save({document_revision:data.source,visibility:'PUBLIC'});
      await page.locator('summary').filter({hasText:'Principles and guidelines'}).click();
      await link('Add principles and guidelines'); await save({code:'VALOR',title:'Public value',description:'Prioritize institutional benefits',visibility:'PUBLIC'});
      await submit('#recorder-work','Submit work plan');
      await decide();
      await area('Needs'); await link('Create campaign');
      await save({title:'Participatory collection',instructions:'Describe the expected benefit',starts_on:data.today,ends_on:data.collectionEnd});
      await page.locator('[name="confirm_manager_only"]').check();
      await Promise.all([page.waitForNavigation(), page.getByRole('button',{name:'Open collection',exact:true}).click()]);
      // Redirects back to #need-<pk> already open that need (app.js revealDisclosure), so only open it when closed.
      const need = page.locator('details[id^="need-"]').filter({has:page.locator('summary',{hasText:'NEC-BROWSER'})});
      const openNeed = async () => { if (!await need.evaluate(el => el.open)) await need.locator('summary').first().click(); };
      await link('New need');
      await save({code:'NEC-BROWSER',unit:data.unit,category:'SERVICE',title:'Service availability',description:'Reduce outages',justification:'Services essential to the public',expected_outcome:'Higher availability',visibility:'PUBLIC'});
      // A need is linked to an organizational objective before it is sent.
      await openNeed();
      await link('Link organizational goal');
      await save({institutional_objective_version:data.oei,rationale:'Contribute to institutional continuity',visibility:'PUBLIC'});
      await openNeed();
      await action('Send need');
      await openNeed();
      await action('Accept in inventory');
      await link('Add criterion');await save({code:'VALOR',name:'Public value',description:'Institutional benefit',weight:'100',visibility:'PUBLIC'});
      await action('Close collection');
      await openNeed();
      await page.locator('[name="score_VALOR"]').fill('5');
      await action('Save score');
      await action('Consolidate inventory and classification');
      await submit('#recorder-inventory','Submit inventory');
      await decide();
      async function newRevision(kind) {
        // Organization-wide separate cycles add one IT tactical plan per unit on demand.
        if (kind === 'TACTICAL') {
          await go(cycleUrl); await cycleAction('New IT tactical plan');
          await save({code:data.code+'-TACT',title:'Browser tactical plan',body:data.body,unit:data.unit});
        }
        await area('Overview');
        const card = page.locator('section.panel').filter({has:page.getByRole('heading',{name:kind === 'STRATEGIC' ? data.code+'-STRAT' : kind === 'TACTICAL' ? data.code+'-TACT' : data.code+'-STRAT-TACT',exact:true})});
        // A plan never approved is drafted from the next action; its card offers no "Draft a new revision".
        await expect(card.getByText('No approved revision.',{exact:true})).toBeVisible();
        await expect(card.getByRole('link',{name:'Draft a new revision',exact:true})).toHaveCount(0);
        await link('Draft the plan');
        if (kind === 'TACTICAL') await pick('strategic_plan_revision',{index:1});
        await save({start_date:data.today,end_date:data.end,next_review:data.review,presentation:'Results-oriented plan',introduction:'Integrated strategy and execution',narrative_visibility:'PUBLIC',no_personnel_reason:'',no_budget_reason:''});
        const returnUrl = page.url();
        await follow(page.locator('a[href*="/assurance/"]'));
        await follow(page.locator('a[href*="/authority/"]'));
        await save({body:data.body});
        await go(returnUrl);
      }
      async function chooseSolution() {
        const workspaceUrl = page.url();
        const revisionId = new URL(workspaceUrl).searchParams.get('revision');
        await go('/manage/management/planning/value/solutions/create/?revision='+revisionId);
        await pick('needs',{index:0}); await pick('goals',{index:0});
        await save({code:'SOL-BROWSER',title:'Sustaining availability',description:'Keep and assess the existing capability with explicit deliveries.',unit:data.unit,owner:data.manager,analysis_level:'SIMPLIFIED',analysis_reason:'Limited reuse, with no relevant change or acquisition.',reconciliation:'The budget reserves support and training; the comparison uses the existing capability.',visibility:'PUBLIC'});
        const solutionUrl = page.url();
        const solutionId = new URL(solutionUrl).pathname.split('/').filter(Boolean).at(-1);
        await link('Add alternative');
        await save({title:'Keep current solution under review',approach:'NO_CHANGE',description:'Track existing availability in this cycle.',expected_benefit:'Sustained availability',risks:'Track failures and revisit the decision if needed.',person_days:'2',assumptions:'Existing resources and entitlements confirmed.'});
        await link('Assess alternatives'); await pick('option',{label:'Keep current solution under review'});
        await fields({requirements:'Keep availability and assess results quarterly.',catalog_analysis:'Catalog and existing initiatives analyzed; no new purchase needed.',conclusion:'GAP',comparison_years:'1'});
        for(const name of await page.locator('textarea[name$="_conclusion"],textarea[name$="_evidence"]').evaluateAll(nodes=>nodes.map(n=>n.name))) {
          await (await reveal(page.locator(`[name="${name}"]`))).fill('Inventory, capacity, cost and risks analyzed; the result will be measured quarterly.');
        }
        await save({}); await Promise.all([page.waitForNavigation(), page.locator('form[action*="/consolidate/"] button').click()]);
        await expect(page.locator('.ui-alert-danger')).toHaveCount(0);
        await link('Choose the solution'); await pick('option',{index:1});
        await save({reason:'The existing capability meets the scope, with tracked risk and results to verify.'});
        await go(workspaceUrl);
        return {solutionId,revisionId,workspaceUrl};
      }
      await newRevision(data.mode === 'SEPARATE' ? 'STRATEGIC' : 'CONSOLIDATED');
      await link('New strategic IT objective');
      await save({new_code:data.code+'-OBJ',title:'Raise availability',description:'Reduce outages',target_description:'99.9% availability',owner:data.manager,visibility:'PUBLIC'});
      await page.locator('summary').filter({hasText:data.code+'-OBJ'}).click();
      await link('Link organizational goal'); await save({institutional_objective_version:data.oei,contribution:'Turn continuity into measurable availability',visibility:'PUBLIC'});
      await link('Add indicator');
      await pick('objective',{index:1});
      await save({indicator:data.indicator,baseline_value:'99',target_value:'99.9',target_date:data.end,visibility:'PUBLIC'});
      await section('Actions and delivery');
      await link('Add goals');await pick('strategic_objective',{index:1});
      await pick('indicator_commitments',{index:0});
      await save({code:'MACRO-META',title:'Sustain availability',description:'Institutional capability',target_description:'Availability maintained',target_date:data.end,owner:data.manager,visibility:'PUBLIC'});
      let chosen = await chooseSolution();
      if(data.mode === 'SEPARATE') {
        await go('/manage/management/planning/content/action/'+chosen.revisionId+'/create/?solution='+chosen.solutionId);await pick('alignment_level','STRATEGIC');await pick('alignment_objective',{index:1});await pick('goal',{index:1});
        await pick('needs',{index:0});
        await save({execution_unit:data.unit,code:'MACRO',title:'Service continuity',description:'Sustain capability',owner:data.manager,planned_start:data.today,planned_end:data.end,monitoring_method:'Quarterly review by the owner with approved measurements.',preliminary_analysis:'Assess existing resources before investing.',execution_scope:'Continuity direction and capability; tactical detailing required.',execution_mode:'SUSTAIN',visibility:'PUBLIC'});
        await go(chosen.workspaceUrl);
        await section('Resources and risks');await link('Add budget');
        await pick('action',{index:1});
        await save({fiscal_year:data.today.slice(0,4),category:'Continuity',planned_amount:'100000',visibility:'PUBLIC'});
        await section('Review and submit');await submit('#recorder-plan','Submit for approval');await decide();await decide();
        await newRevision('TACTICAL');
        chosen = await chooseSolution();
      }
      await section('Actions and delivery');
      await pick('state','INCLUDED');await action('Save decision');
      // Tactical hierarchy: IT strategic objective → tactical objective → operational objective → action.
      await link('Add tactical objectives');await pick('strategic_objective',{index:1});
      await save({code:'OT-BROWSER',title:'Resilient services',description:'Tactical breakdown of the strategic objective',owner:data.manager,visibility:'PUBLIC'});
      await link('Add operational objectives');await pick('tactical_objective',{index:1});
      await save({code:'OO-BROWSER',title:'Eliminate single points of failure',description:'Operational result for the period',owner:data.manager,visibility:'PUBLIC'});
      await go('/manage/management/planning/content/action/'+chosen.revisionId+'/create/?solution='+chosen.solutionId);
      await pick('contributing_goals',{index:0});
      await pick('alignment_level','OPERATIONAL');await pick('alignment_objective',{index:1});
      await pick('needs',{index:0});
      if(data.mode === 'SEPARATE') await pick('strategic_action',{index:1});
      await save({execution_unit:data.unit,code:'ACAO-BROWSER',title:'Deploy redundancy',description:'Assess the existing redundancy and track its sufficiency before investing.',owner:data.manager,planned_start:data.today,planned_end:data.end,execution_scope:'Redundancy, operator training and service availability verification.',execution_mode:'SUSTAIN',estimated_person_days:'2',monitoring_method:'The owner assesses availability quarterly with approved measurements.',handover_requirements:'Owner acceptance, support and operations documentation.',visibility:'PUBLIC'});
      const actionUrl = chosen.workspaceUrl;
      await go(actionUrl);
      await follow(page.locator('a[href*="/assurance/"]'));
      const assuranceUrl = page.url();
      const revisionId = new URL(assuranceUrl).pathname.split('/').at(-3);
      await go('/manage/management/planning/content/resource-envelope/'+revisionId+'/create/');
      await save({unit:data.unit,fiscal_year:data.today.slice(0,4),available_budget:'100000',available_person_days:'100',operating_person_days:'20',assumptions:'Capacity confirmed, with a reserve for operations.',visibility:'PUBLIC'});
      // A classified budget item and a training action feed the tactical Resources panels.
      await go('/manage/management/planning/content/budget/'+revisionId+'/create/');
      await pick('action',{index:1});
      await save({fiscal_year:data.today.slice(0,4),category:'Sustainment',planned_amount:'50000',expense_nature:'33904006',visibility:'PUBLIC'});
      await go('/manage/management/planning/content/personnel/'+revisionId+'/create/');
      await pick('action',{index:1});
      await pick('training_track',{label:'DevOps and SRE'});
      await save({code:'CAP-DEVOPS',title:'DevOps training',competency_gap:'Manual deployment automation',planned_response:'Training class',owner:data.manager,due_date:data.end,estimated_people:'4',kind:'TRAINING',unit:data.unit,visibility:'PUBLIC'});
      await go(actionUrl);
      await section('Resources and risks');await link('Add risks');
      await save({code:'RISCO-BROWSER',title:'Delivery delay',description:'Risk to availability',probability:'2',impact:'3',response:'MITIGATE',treatment:'Track deliveries',risk_register_justification:'Risk limited to the schedule, below escalation thresholds; tracked in this plan.',owner:data.manager,due_date:data.end,visibility:'PUBLIC'});
      await link('Add critical success factors');await save({title:'Management support',description:'Timely decisions',visibility:'PUBLIC'});
      await section('Review and submit');await expect(page.locator('body')).toContainText('Content ready for submission');
      await submit('#recorder-plan','Submit for approval');await decide();await decide();
      console.log(JSON.stringify({resumeUrl:page.url(),cycleUrl}));
      return;
    }
    await go(data.resumeUrl);
    await area('Plan');await section('Actions and delivery');if (!await page.locator('#group-action').evaluate(el => el.open)) await page.locator('#group-action > summary').click();await link('Action execution');await link('Create project from action');await save({code:data.code+'-PROJ'});
    await expect(page.getByRole('heading',{name:'Links with IT planning'})).toBeVisible();
    await page.getByRole('link',{name:/^ACAO-BROWSER — Deploy redundancy/}).first().click();
    // Periods are listed earliest due first; the first one ends today (the Python test shortened it).
    await area('Monitoring');await page.locator('a.version-row').first().click();
    const periodUrl = page.url();
    // Budget execution comes from the finance ledger; periods no longer take manual budget reports.
    for(const name of ['Indicators','Objectives','Actions','Staff']) {
      await go(periodUrl);
      const panel = page.locator('section.panel').filter({has:page.getByRole('heading',{name,exact:true})});
      if(!(await panel.getByRole('link',{name:'Update',exact:true}).count())) continue;
      await panel.getByRole('link',{name:'Update',exact:true}).first().click();
      if(name==='Indicators') await save({actual_value:'99.9',narrative:'Value measured in the period'});
      else if(name==='Staff') {await pick('status',{index:1});await save({progress_percent:'50',people_reached:'3',narrative:'First class completed'});}
      else if(name==='Objectives') {
        // The key results already show 100%; a different progress needs a justification.
        await pick('status',{index:1});await fields({progress_percent:'40',narrative:'Execution confirmed by the team'});
        await page.locator('.form-actions-sticky button[type="submit"]').click();
        await expect(page.locator('.error-summary')).toContainText('calculated from key results');
        await save({deviation_reason:'Indicator met before the objective deliveries were completed.'});
      }
      else {await pick('status',{index:1});await save({progress_percent:'40',narrative:'Execution confirmed by the team'});}
    }
    await go(periodUrl);if(await page.locator('#lessons-learned').count()) await page.locator('#lessons-learned').fill('Validate results and operational capacity before renewing the plan.');await submit('#recorder-monitoring','Close period and submit');await decide();
    await expect(page.locator('body')).toContainText('approved results');
    await link('Back to plan');await area('Plan');await section('Resources and risks');
    const detailedResources = page.locator('details > summary').filter({hasText:'Detailed resource statements'});
    if (await detailedResources.count() && await detailedResources.locator('..').getAttribute('open') === null) await detailedResources.click();
    for(const name of ['Sustaining operations versus projects','Training by track','Budget execution','Planned budget by economic class']) await expect(page.getByRole('heading',{name,exact:true})).toBeVisible();
    const panel = name => page.locator('section.panel').filter({has:page.getByRole('heading',{name,exact:true})});
    await expect(panel('Training by track').locator('tbody tr td')).toHaveText(['DevOps and SRE','1','4','3']);
    await expect(panel('Budget execution').locator('tbody tr')).toContainText(['Operating expenditure (OPEX)']);
    await expect(panel('Budget execution').locator('tbody tr')).toContainText(['50.0%']);
    await expect(panel('Planned budget by economic class')).toContainText('Operating expenditure (OPEX)');
    await page.screenshot({path:'/artifacts/'+data.mode+'-resources.png',fullPage:true,animations:'disabled'});
    await section('Actions and delivery');
    await page.screenshot({path:'/artifacts/'+data.mode+'-desktop.png',fullPage:true,animations:'disabled'});
    await page.setViewportSize({width:768,height:1000});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth)).toBe(false);
    await page.screenshot({path:'/artifacts/'+data.mode+'-tablet.png',fullPage:true,animations:'disabled'});
    await page.setViewportSize({width:390,height:844});
    await expect(page.getByLabel('Planning phase', {exact:true})).toBeVisible();
    await Promise.all([
      page.waitForURL(/tab=overview/, {waitUntil:'load'}),
      page.getByLabel('Planning phase', {exact:true}).selectOption('overview'),
    ]);
    await Promise.all([
      page.waitForURL(/tab=plan/, {waitUntil:'load'}),
      page.getByLabel('Planning phase', {exact:true}).selectOption('plan'),
    ]);
    await section('Actions and delivery');
    const overflow = await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth);
    expect(overflow,'The screen must fit the phone width').toBe(false);
    await page.screenshot({path:'/artifacts/'+data.mode+'-mobile.png',fullPage:true,animations:'disabled'});
    await go(data.mobileEditUrl);
    await save({description:"Detailed execution on the small screen."});
    if (!await page.locator("#group-action").evaluate(el => el.open)) await page.locator("#group-action > summary").click();
    await expect(page.locator("#group-action")).toContainText("Detailed execution on the small screen.");
    expect(errors).toEqual([]);
    console.log(JSON.stringify({cycleUrl,mode:data.mode}));
  } catch(e) {
    await context.tracing.stop({path:'/artifacts/'+data.mode+'-trace.zip'});
    await page.screenshot({path:'/artifacts/'+data.mode+'-failure.png',fullPage:true,animations:'disabled'});
    console.error(page.url());console.error((await page.locator('main').innerText()).slice(-7000));throw e;
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
