/* Durable real-login journey; fixture setup is recorded separately by compliance_risk.py. */
const fs = require('node:fs');
const path = require('node:path');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const {login, reveal, csrfToken} = require('./helpers');
const out = process.env.GRC_JOURNEY_OUTPUT;
const setup = JSON.parse(fs.readFileSync(path.join(out,'setup.json')));
const engine = process.env.GRC_JOURNEY_BROWSER;
const state = {startedAt:new Date().toISOString(), assessments:[], reports:[], grcReports:[]};
const steps = [], accessibility = [], contexts = new Map();
let browser, context, page, actor;
const names = {bruno:'bruno.governanca',diego:'diego.arquiteto',carla:'carla.conformidade',hugo:'hugo.auditor',operator:'operator.local'};
const roles = {bruno:'Governance and risk owner',diego:'First line',carla:'Second line',hugo:'Auditor',operator:'Institutional reviewer'};
async function submitAndWait(locator, options) {
  await Promise.all([
    page.waitForNavigation({waitUntil:'domcontentloaded',timeout:90000}),
    locator.click(options),
  ]);
}
async function concludeAction(form) {
  const submit = form.getByRole('button', {name:'Conclude action', exact:true});
  await submit.focus();
  await Promise.all([
    page.waitForNavigation({waitUntil:'domcontentloaded'}),
    submit.press('Enter'),
  ]);
}
const button = name => {
  const locator=page.getByRole('button',{name,exact:true});
  if(name!=='Export report') {
    const click=locator.click.bind(locator);
    locator.click=options=>submitAndWait({click},options);
  }
  return locator;
};
const link = name => page.getByRole('link',{name,exact:true});
async function shot(title, description='', extra={}) {
  await page.waitForLoadState('domcontentloaded');
  let persistence=null;
  if(setup.risk) {
    const response=await page.request.get(`/api/v1/management/risks/${setup.risk}/`);
    if(response.ok()) {const data=await response.json();persistence={method:'authenticated API GET',status:data.status,residual_score:data.residual_score,id:data.id};}
    else persistence={method:'authenticated API GET',http_status:response.status()};
  }
  await page.evaluate(()=>window.scrollTo(0,0));
  const image=`screenshots/${String(steps.length+1).padStart(3,'0')}.png`;
  await page.screenshot({path:path.join(out,image),fullPage:true,animations:'disabled',mask:[page.locator('input[type=password]')]});
  steps.push({number:steps.length+1,title,description,actor:names[actor]||actor,role:roles[actor]||(setup.actor_roles?.[actor]||[]).map(r=>r.role__name).join(', ')||actor,authorization_roles:setup.actor_roles?.[names[actor]||actor],url:page.url(),time:new Date().toISOString(),image,persistence,expected:typeof description==='string'&&description?description:title,observed:await page.locator('main h1,.content-heading').first().textContent().catch(()=>''),alerts:await page.locator('.error-summary,.ui-alert-danger,.ui-alert-warning').allTextContents(),...extra});
  fs.writeFileSync(path.join(out,'steps.json'),JSON.stringify(steps,null,2));
  console.log(`${steps.length} ${actor}: ${title}`);
}
async function as(person) {
  if(actor===person && contexts.has(person)) return;
  const destination=page?.url();
  actor=person;
  if(!contexts.has(person)) {
    const ctx=await browser.newContext({baseURL:setup.baseURL,locale:'en-US',timezoneId:'America/Sao_Paulo',viewport:{width:1440,height:1000},reducedMotion:'reduce'});
    await ctx.tracing.start({screenshots:true,snapshots:true});
    const tab=await ctx.newPage(); tab.setDefaultTimeout(60000); tab.setDefaultNavigationTimeout(90000); tab.on('dialog',d=>d.accept());
    tab.on('response',r=>{if(r.status()>=500)fs.appendFileSync(path.join(out,'server-errors.jsonl'),JSON.stringify({actor:person,url:r.url(),status:r.status(),time:new Date().toISOString()})+'\n');});
    tab.on('pageerror',error=>fs.appendFileSync(path.join(out,'browser-errors.jsonl'),JSON.stringify({actor:person,error:error.message})+'\n'));
    contexts.set(person,{context:ctx,page:tab});
    ({context,page}=contexts.get(person));
    await login(page,names[person]||person);
    await page.waitForURL(url => url.pathname.startsWith('/manage/'));
    await expect(page.locator('main h1').first()).toBeVisible();
    await shot('Real login completed',names[person]||person);
  }
  ({context,page}=contexts.get(person));
  if(destination?.startsWith(setup.baseURL+'/manage/')) await page.goto(destination);
}
async function fields(values, scope) {
  scope ||= page;
  for(const [name,value] of Object.entries(values)) {
    let field=scope.locator(`[name="${name}"]`).first(); await reveal(field);
    await field.evaluate(el=>{for(let p=el.parentElement;p;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true;});
    const type=await field.getAttribute('type');
    if(type==='radio') await scope.locator(`[name="${name}"][value="${value}"]`).check();
    else if(type==='checkbox') await field.setChecked(!!value);
    else if(await field.evaluate(el=>el.tagName)==='SELECT') await field.selectOption(value);
    else await field.fill(String(value));
  }
}
async function file(name,text,scope=page) {
  await scope.locator(`[name="${name}"]`).setInputFiles({name:'ssdp-evidence.txt',mimeType:'text/plain',buffer:Buffer.from(text)});
}
async function saveBrowserExport(locator, destination) {
  if(engine!=='webkit') {
    const event=page.waitForEvent('download');await locator.click();
    await(await event).saveAs(destination);return;
  }
  // The isolated Linux WebKit runtime renders CSV attachments inline (see the
  // independent download probe). Preserve the actual UI navigation response.
  const url=new URL(await locator.getAttribute('href'),page.url()).href;
  const responseEvent=page.waitForResponse(r=>r.url()===url);
  const downloadEvent=page.waitForEvent('download',{timeout:3000}).catch(()=>null);
  await locator.click();const response=await responseEvent;const download=await downloadEvent;
  expect(response.status()).toBe(200);
  expect((await response.allHeaders())['content-disposition']).toContain('attachment');
  let integrity=null;
  if(download) await download.saveAs(destination);
  else {
    const observed=await response.body();
    const original=await page.request.get(url);
    expect(original.status()).toBe(200);
    const bytes=await original.body();
    const digest=data=>require('node:crypto').createHash('sha256').update(data).digest('hex');
    // WebKit's protocol decodes inline text and may discard its UTF-8 BOM.
    // Keep that UI observation, and prove byte integrity by an identified GET.
    fs.mkdirSync(path.join(out,'inline-exports'),{recursive:true});
    fs.writeFileSync(path.join(out,'inline-exports',path.basename(destination)),observed);
    fs.writeFileSync(destination,bytes);
    integrity={kind:'authenticated HTTP GET integrity proof',url,observedBytes:observed.length,originalBytes:bytes.length,observedSha256:digest(observed),originalSha256:digest(bytes)};
  }
  fs.appendFileSync(path.join(out,'browser-exports.jsonl'),JSON.stringify({url,file:path.basename(destination),method:download?'browser download event':'browser UI inline response + identified HTTP integrity proof',integrity,headers:await response.allHeaders(),time:new Date().toISOString()})+'\n');
}
async function a11y(screen) {
  const result=await new AxeBuilder({page}).withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
  accessibility.push({screen,engine,actor,url:page.url(),violations:result.violations,passes:result.passes.length});
  fs.writeFileSync(path.join(out,'accessibility.json'),JSON.stringify(accessibility,null,2));
  const focusPath=[];
  // Start at the page's first link: a form's last field can otherwise tab into browser chrome.
  await page.locator('a[href]').first().focus();
  for(let i=0;i<8;i++) {
    await page.keyboard.press('Tab');await expect(page.locator(':focus')).toHaveCount(1);await expect(page.locator(':focus')).toBeVisible();
    focusPath.push(await page.locator(':focus').evaluate(el=>({tag:el.tagName,id:el.id,name:el.getAttribute('name'),text:(el.textContent||'').trim().slice(0,80)})));
  }
  await page.keyboard.press('Shift+Tab');await expect(page.locator(':focus')).toBeVisible();
  accessibility.at(-1).focus_path=focusPath;
  fs.writeFileSync(path.join(out,'accessibility.json'),JSON.stringify(accessibility,null,2));
  await shot(`Keyboard and accessibility: ${screen}`,`${result.violations.length} violations; ${result.passes.length} rules passed.`);
  await page.setViewportSize({width:390,height:844});
  const width=await page.evaluate(()=>({document:document.documentElement.scrollWidth,viewport:innerWidth}));
  await shot(`390 px width: ${screen}`,'Focus and content check at mobile width.',{width});
  expect(width.document).toBeLessThanOrEqual(width.viewport+1);
  await page.setViewportSize({width:1440,height:1000});
}
async function evaluate() {
  await link('Perform assessment').click();
  await fields({result:'PARTIAL',actual_maturity:'2',justification:'V09/V10 lack a checklist and security approval.', 'tests-0-result':'FAIL','tests-0-notes':'8/10 releases compliant; V09/V10 need correction.'});
  await fields({risks:setup.risk});
  await page.getByText('Add evidence',{exact:true}).click();
  await fields({'evidence-title':'Initial SSDP sample'});
  await file('evidence-file','FICTITIOUS: V01-V08 compliant; V09 and V10 lack a checklist and security approval.');
  await a11y('assessment');
}

async function ssdp() {
      await page.goto(setup.campaignCreate);
      await fields({ name: `SSDP ${setup.run} — release review`, starts_on: setup.today, due_date: setup.due, reviewer: setup.carla });
      await expect(page.locator('[data-control-picker]')).toContainText('TDA-06');
      await shot("Create the campaign and check owners", "Bruno selects TDA-06 from the new baseline, the period and Carla as reviewer. The campaign creates the assessment assigned to Diego.");
      await button('Create campaign').click();
      await expect(page).toHaveURL(/\/campaigns\/[\da-f-]{36}\/(\?.*)?$/);
      const campaignURL = page.url();
      await page.locator('tbody a').filter({ hasText: 'TDA-06' }).click();
      const assessmentURL = page.url();
      await page.goto(setup.campaignCreate);
      await fields({name:`Duplicate ${setup.run}`,starts_on:setup.today,due_date:setup.due,reviewer:setup.carla});
      await button('Create campaign').click();
      await expect(page.locator('.error-summary,.ui-alert-danger').first()).toContainText('already open');
      await shot('Exception: duplicate campaign for a control in progress rejected');
      await page.goto(assessmentURL);
      await as('diego');
      await page.reload();
      await evaluate();
      await fields({'evidence-valid_until':'2000-01-01'});
      await button('Save and submit').click();
      await expect(page.getByRole('region',{name:'Pending items from the last save'})).toContainText('not expired');
      await shot('Exception: expired evidence blocks submission');
      await fields({risks:[]});
      await page.getByText('Add evidence',{exact:true}).click();
      await fields({'evidence-title':'Current SSDP sample'});
      await file('evidence-file','FICTITIOUS: current sample of the ten releases.');
      await button('Save and submit').click();
      await expect(page.getByRole('region',{name:'Pending items from the last save'})).toContainText('risk');
      await shot('Exception: failed test without a linked risk rejected');
      await fields({risks:setup.risk});
      await shot("Assess, attach current evidence and submit", "Diego records the V01 to V10 sample: V09/V10 lack security approval. Partial result, failed test and linked risk; evidence and assessment go to review.");
      await button('Save and submit').click();
      await expect(page).toHaveURL(assessmentURL);
      await expect(button('Validate assessment')).toHaveCount(0);
      await shot('Executor has no independent review action');
      const withdrawal=page.locator('form[action*="/withdraw/"]');
      await fields({reason:'Withdraw to check the criteria before review.'},withdrawal);
      await submitAndWait(withdrawal.getByRole('button',{name:'Withdraw',exact:true}));
      await shot('Justified withdrawal of the submitted assessment');
      await button('Submit evaluation').click();
      await as('carla');
      await page.reload();
      await page.getByText('Return for correction', { exact: true }).click();
      const returnForm=page.locator('form[action*="/return/"]');
      await returnForm.locator('[name=return-notes]').fill('Detail V09 and V10 and the selection criterion for the ten releases.');
      await shot('Return for adjustments by the second line','Carla returns the assessment with a reason; Diego must correct and resubmit.');
      await submitAndWait(returnForm.getByRole('button',{name:'Return',exact:true}));await shot('Assessment returned with the second line\'s justification');
      await as('diego');await page.reload();await submitAndWait(link('Perform assessment'));
      await fields({justification:'V01 to V10 sample, selected from releases published in the period: V09 and V10 lack security approval; risk and correction plan recorded.'});
      await page.getByRole('button',{name:'Save and submit',exact:true}).press('Enter');
      const confirmation=page.getByRole('dialog',{name:'Review changes before resubmitting'});
      await expect(confirmation).toBeVisible();
      await submitAndWait(confirmation.getByRole('button',{name:'Confirm resubmission',exact:true}));
      await expect(page).toHaveURL(/\/assessments\/[\w-]+\/(\?.*)?$/);
      await as('carla');await page.reload();
      await page.getByText('Forward correction in this review', { exact: true }).click();
      await fields({ severity: 'HIGH', remediation_due_date: setup.due, action_title: 'Review V09 and V10 and control release approvals', action_description: 'Review V09 and V10, regularize evidence and block new releases without checklist and approver.', action_owner: setup.diego, action_due_date: setup.due });
      await page.locator('[name="create_action"]').check();
      await shot("Approve the partial assessment and forward the correction", "Carla checks tests, risks and evidence and forwards the action to Diego. Approving the record keeps the partial result and requires correction.");
      await button('Validate assessment').click();
      await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
      const findingURL = page.url();
      await expect(link(`${setup.riskCode} — Release security review failure`)).toBeVisible();
      await shot("Check the finding, risk and assigned action", "The finding keeps the risk and owner. The campaign's administrative completion preserves the nonconformity.");
      await as('diego');
      await page.reload();
      const disposition = page.locator('#finding-disposition form');
      const existingAction = await disposition.locator('[name=action] option').evaluateAll(options => options.find(option => option.value)?.value);
      expect(existingAction).toBeTruthy();
      await fields({decision:'CORRECT', rationale:'Execute the action already forwarded by the reviewer and independently verify the correction.', action:existingAction}, disposition);
      await submitAndWait(disposition.getByRole('button', {name:'Record decision', exact:true}));
      await shot('Corrective decision linked to the existing action', 'The owner records the decision without creating duplicate work.');
      await as('bruno'); await externalDecision(`DEC-${setup.run}-INTERNAL`);
      await as('diego'); await page.goto(findingURL);
      const completion = page.locator('form[action*="/move/COMPLETED/"]');
      await fields({ title: 'Proof of remediation', completion_notes: 'V09 and V10 reviewed; checklist and approver recorded. Release gate reviewed.' }, completion);
      await file('file', 'FICTITIOUS — SSDP: review of V09 and V10 completed. All ten releases have checklist and approval. The release gate requires security validation.', completion);
      await shot("Prove and complete the corrective action", "Diego attaches fictitious proof of the V09/V10 review and completes the action. An independent reviewer examines the proof.");
      await concludeAction(completion);
      await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);await shot('Correction completed; awaiting independent confirmation');
      await expect(page.getByRole('link', { name: 'Confirm correction', exact: true })).toHaveCount(0);
      await as('carla');
      await page.goto(findingURL);
      await page.getByRole('region',{name:'Correction check'}).getByRole('link',{name:'Confirm correction',exact:true}).click();
      await expect(page.locator('main')).toContainText('V09 and V10 reviewed; checklist and approver recorded.');
      await fields({ result: 'PASS', notes: 'The proof shows V09 and V10 with checklist and approver, and the release gate requires security validation.' });
      await a11y('confirmation');
      await shot("Confirm the correction independently", "Carla, who took no part in the correction, checks the completed action and its proof and confirms it. No new campaign or assessment is created; the partial assessment is preserved.");
      await button('Record decision').click();
      await expect(page.locator('#finding-followup-title').locator('..')).toContainText('Correction verified');
      const findingId = new URL(findingURL).pathname.split('/').filter(Boolean).at(-1);
      const verified = await page.request.get(`/api/v1/management/compliance/findings/${findingId}/`);
      expect(verified.status()).toBe(200);
      const tracking = (await verified.json()).followup;
      expect(tracking.verification).toBe('verified');
      expect(tracking.pending).toBe(false);
      await page.goto(findingURL);
      await shot('Verified correction with all internal obligations fulfilled', 'The API and finding page retain the original finding and report the completed follow-up.');
      await page.goto(campaignURL);
      await link('Export results').click();
      await fields({ format: 'BOTH' });
      await shot("Request the campaign PDF and CSV", "Carla uses Export Results, selects both formats and queues file generation.");
      await button('Generate report').click();
      await expect(page).toHaveURL(url=>url.pathname===setup.reports);
      await expect(page.locator('#report-results tbody tr').nth(1)).toBeVisible();
      state.assessments.push(assessmentURL.split('?')[0].split('/').at(-2));
      state.findingURL=findingURL; state.campaignURL=campaignURL; fs.writeFileSync(`${out}/ssdp-state.json`, JSON.stringify({findingURL,campaignURL,assessmentURL}));

}
async function externalAudit() {
      await as('carla');
      await page.goto(setup.auditCreate);
      await fields({ reference: `AUD-${setup.run}`, title: 'External access audit', audit_firm: 'Demo audit firm', scope: 'Authorization controls and periodic access review.', starts_on: setup.today, expected_report_on: setup.due });
      await shot("Register a simulated external audit", "Carla records reference, scope, fictitious firm, dates and report deadline. No message is sent to the external authority.");
      await button('Save').click();
      await expect(page).toHaveURL(/\/external-audits\/[\w-]+\/(\?.*)?$/);
      const auditURL = page.url();
      await link('Record audit request').click();
      await fields({ reference: `DIL-${setup.run}`, title: 'Access sample request', request_text: 'Provide the list of accounts and current authorizations.', received_on: setup.today, response_due_date: setup.due, owner: setup.diego });
      await shot("Assign the diligence to the first line", "Carla records the received request, the deadline and Diego as owner.");
      await button('Save').click();
      await expect(page).toHaveURL(/\/diligences\/[\w-]+\/(\?.*)?$/);
      const diligenceURL = page.url();
      await as('diego');
      await page.reload();
      await fields({ title: 'Demo account list', direction: 'RESPONSE' });
      await file('file', 'FICTITIOUS DATA: ten accounts with current authorizations.');
      await button('Register document').click();
      await a11y('diligence');
      await fields({ response_text: 'We provide the list of accounts and current authorizations, as in the registered document.' });
      await shot("Prepare a response with supporting documents", "Diego attaches a fictitious document, drafts the response and submits it to the second line.");
      await button('Submit for second-line review').click();
      await as('carla');
      await page.goto(auditURL);
      await expect(link('Review the answer')).toBeVisible();
      await shot("Open the review from the pending list", "Carla checks next steps, owners and deadlines and opens the response for independent review.");
      await link('Review the answer').click();
      await button('Approve reply').click();
      await fields({ delivery_reference: 'PROTO-DEMO-DIL-001' });
      await shot("Record the external submission of the approved response", "Carla records a fictitious filing reference after approval. The system records the institutional submission without sending the response automatically.");
      await button('Register external upload').click();
      await fields({ notes: 'Receipt confirmed on the demo filing; diligence fulfilled.' });
      await shot("Confirm receipt and close the diligence", "Carla documents the simulated receipt and closes the diligence, preserving documents, review and filing reference.");

      await button('Close audit request').click();
      await expect(button('Close audit request')).toHaveCount(0);
      await page.goto(auditURL);
      await link('Register report').first().click();
      await fields({ reference: `RPT-${setup.run}`, title: 'Final report — periodic access review', issued_on: setup.today, received_on: setup.today, response_due_date: setup.due });
      await file('file', 'TRAINING REPORT. Finding DEMO-FND-01: formalize the frequency of the access review.');
      await button('Save').click();
      await expect(link('Original download')).toBeVisible();
      await shot("Register and preserve the original external report", "Carla attaches the received fictitious report and checks the original and its SHA-256 are available.");
      await link('Register finding').click();
      await fields({ reference: `FND-${setup.run}`, title: 'Formalize the periodic access review', description: 'The frequency of and responsibility for the review need to be formalized.', recommendation: 'Document the schedule and owners.', severity: 'MEDIUM', owner: setup.diego, response_due_date: setup.due, remediation_due_date: setup.due });
      await shot("Register the external finding and its owners", "Carla keeps the observation and recommendation and sets severity, executor and deadlines.");
      await button('Save').click();
      await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
      const externalFindingURL = page.url();
      await page.locator('#finding-link-risks > summary').click();
      await fields({ risks: setup.risk });
      await button('Save related institutional risks').click();
      await as('diego');
      await page.goto(externalFindingURL);
      const disposition=page.locator('form[data-disposition-form]');
      await fields({ decision: 'CORRECT', rationale: 'Formalize and document the review schedule.', title: 'Formalize the review schedule', description: 'Define frequency, owners and expected evidence.', owner: setup.diego, due_date: setup.due },disposition);
      await shot("Link the risk and plan the finding's action", "Carla records the triage with the central risk. Diego describes the action, executor and deadline.");
      await submitAndWait(disposition.getByRole('button',{name:'Record decision',exact:true}));
      await expect(page).toHaveURL(url=>url.pathname===new URL(externalFindingURL).pathname);
      await as('diego');
      await page.goto(externalFindingURL);
      await fields({ response_text: 'Management acknowledges the need and assigned formalizing the schedule to Diego, within the recorded deadline. The action remains in progress and will have its own proof.' });
      await shot("Submit a formal response to the finding", "Diego records the institutional position and correction commitment. The response distinguishes a commitment from a completed action.");
      await button('Submit to second-line review').click();
      await as('carla');
      await page.reload();
      await button('Approve reply').click();
      await fields({ delivery_reference: 'PROTO-DEMO-FND-001' });
      await shot("Review the response and record the filing reference", "Carla approves the response and records the simulated external submission. The submission does not complete the corrective action.");
      await button('Register upload').click();
      await page.goto(auditURL);
      await page.getByRole('button',{name:'More actions',exact:true}).click();
      await page.getByRole('button',{name:'Close audit',exact:true}).click();
      await fields({justification:'Diligence closed and formal response sent; corrective action remains tracked independently.'});
      await expect(button('Close audit')).toBeEnabled();
      await shot("Check the administrative closure requirements", "Carla checks the report, closed diligence and submitted response. The corrective action remains open.");
      await button('Close audit').click();
      await expect(button('Close audit')).toHaveCount(0);
      await expect(page.getByText('Formalize the review schedule', { exact: false })).toBeVisible();
      await shot("Track the correction after closing the audit", "The audit is administratively closed. The open action remains visible and requires its own proof of execution.");
      await as('hugo');
      await page.goto(diligenceURL);
      await expect(button('Register document')).toHaveCount(0);
      await expect(button('Approve reply')).toHaveCount(0);

state.auditURL=auditURL; state.externalFindingURL=externalFindingURL;
}

const riskURL=()=>`/manage/management/risks/${setup.risk}/`;
const planningURL=section=>`${state.planBase}?tab=plan&section=${section}&revision=${state.revision}`;
async function prepareRiskAndPlanning() {
  await as('bruno');
  await page.goto('/manage/management/risks/create/');
  setup.riskCode=`GRC-${setup.run}`.toUpperCase();
  await fields({code:setup.riskCode,title:'Release security review failure',description:'V09 and V10 released without checklist and security approval.',unit:setup.tic,owner:setup.bruno,status:'TREATING',probability:'4',impact:'5',residual_probability:'3',residual_impact:'4',response:'MITIGATE',treatment_plan:'Review the ten releases and demonstrate TDA-06.',due_date:setup.due,next_review:setup.due,external_decision_required:true,requested_resources:'Review team and approved checklist.'});
  const cat=page.locator('[name=category]'); await reveal(cat); await cat.selectOption(await cat.locator('option').evaluateAll(opts=>opts.find(o=>o.value)?.value));
  await button('Save').click();
  await expect(page.locator('.error-summary,.ui-alert-danger').first()).toContainText('this risk');
  await expect(page.locator('[name=description]')).toHaveValue('V09 and V10 released without checklist and security approval.');
  await expect(page.locator('#risk-planning')).toContainText('Save the new risk as Open');
  await shot('OBS-01: new risk rejected without planning','Specific message; values preserved; guidance to save as Open.');
  await fields({status:'OPEN'}); await button('Save').click();
  await expect(page).toHaveURL(/\/risks\/[\w-]+\/(\?.*)?$/);
  setup.risk=page.url().split('?')[0].split('/').at(-2); state.risk=setup.risk; state.riskCode=setup.riskCode;
  await expect(page.locator('#risk-planning')).toContainText('No planning link');
  await shot('Risk saved as Open, without an implicit link');
  await a11y('risk');
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBeTruthy();
  await shot('Risk and guidance at 390 px'); await page.setViewportSize({width:1440,height:1000});
  await link('Edit').click(); await fields({status:'TREATING'}); await button('Save').click();
  await expect(page.locator('#risk-planning')).toContainText('No planning link');
  await shot('OBS-01: edit rejected without changing the risk','Planning and external decision are distinct gates.');
  await page.goto(setup.planCreate); await button('Save').click(); await expect(page).toHaveURL(url=>url.searchParams.has('revision'));
  state.revision=new URL(page.url()).searchParams.get('revision'); expect(state.revision).toBeTruthy();
  state.planBase=new URL(page.url()).pathname;
  await shot('New planning revision created through the interface', '', {key:'planning-revision-created', revision:state.revision});
  await page.goto(planningURL('actions'));
  const edit=page.getByRole('link',{name:'Edit: Deploy service platform redundancy',exact:true,includeHidden:true});
  await (await reveal(edit)).click(); state.action=page.url().split('?')[0].split('/').at(-3);
  const risks=page.locator('[name=governance_risks]'); await reveal(risks);
  const selected=await risks.locator('option:checked').evaluateAll(opts=>opts.map(o=>o.value));
  await fields({governance_risks:[...selected,setup.risk],execution_scope:'Service resilience and security review of SSDP releases.'}); await button('Save').click();
  await shot('Risk linked to the editable revision\'s action');
  await page.goto(riskURL()); await expect(page.locator('#risk-planning')).toContainText('Linked planning without current authorization');
  await shot('Linked coverage not yet authorized');
  await page.goto(`/manage/management/planning/revisions/${state.revision}/baseline/create/`);
  await fields({program:setup.program,release:setup.release,parent_revision:setup.parentBaseline,action:state.action,scope:'SSDP and release review',expected_result:'Ten releases with checklist and approval',verification_method:'TDA-06 sample',resources:'Existing team'});
  await button('Save').click();
  state.baseline=page.url().split('?')[0].split('/').at(-3);
  expect(state.baseline).toMatch(/^[\da-f-]{36}$/);
  await shot('New baseline and commitment created through the interface');
  await page.goto(`/manage/management/compliance/baselines/${state.baseline}/`);
  const defaults=page.locator('form[action*="/defaults/"]');
  await fields({owner:setup.diego,target_maturity:'3',only_unset:false},defaults);
  await submitAndWait(defaults.getByRole('button',{name:'Apply to all',exact:true}));
  if (await button('Confirm and apply').isEnabled()) await button('Confirm and apply').click();
  else {
    await expect(page.locator('main')).toContainText('applying now would have no effect');
    await link('Cancel').click();
  }
  await shot('RASCI and configuration of the new baseline confirmed');
  // Discover the effective TDA-06 through the authenticated API (read-only setup).
  const rows=[];let next=`/api/v1/management/compliance/program-controls/?baseline=${state.baseline}`;
  while(next) {const response=await page.request.get(next);expect(response.status()).toBe(200);const payload=await response.json();rows.push(...(payload.results||payload));next=payload.next;}
  const tda=rows.find(r=>r.baseline===state.baseline && (r.control_code==='TDA-06'||r.control===setup.catalogControl));
  expect(tda,JSON.stringify(rows)).toBeTruthy(); expect(tda.owner).toBe(Number(setup.diego)); expect(tda.target_maturity).toBe(3); setup.control=tda.id;
  await page.goto(`/manage/management/compliance/program-controls/${setup.control}/edit/`);
  await fields({execution_mode:'LOCAL',implementation_guidance:'The unit performs and demonstrates the security review of the ten SSDP releases.'});
  await button('Save configuration').click();await shot('TDA-06 configured for local execution before activation');
  // A revised plan must reconsider inherited proposals and solution choices.
  // Keep these gates: resolving them is part of elaboration, not fixture bypass.
  await page.goto(planningURL('actions'));
  const proposals=page.locator('#group-improvement-proposal details');
  for(let i=0;i<await proposals.count();i++) {
    await (await reveal(proposals.nth(i).getByRole('link',{name:/^Edit:/,includeHidden:true}))).click();
    await fields({disposition:'INCLUDE',action:state.action,rationale:'Include the received improvement in the revised action; fictitious proof in this journey.'});
    await button('Save').click(); await shot('Improvement from the earlier revision analyzed and included');
  }
  await page.goto(planningURL('solutions')); await page.getByRole('link',{name:/ACE-SOLUTION-01/}).first().click();
  const solutionURL=page.url();
  await link('Add alternative').click();
  await fields({title:'Review the solution and its releases',approach:'REUSE',description:'Keep the solution with a security review of ten releases and a traceable checklist.',expected_benefit:'Demonstrated availability and security of releases.',risks:'Unreviewed releases require mitigation and reassessment.',initial_cost:'0',annual_running_cost:'0',migration_cost:'0',retirement_cost:'0',person_days:'20',assumptions:'Existing resources reassessed for the simulation.'});
  await button('Save').click();
  await shot('Solution alternative recorded for the revision');
  await expect(page.locator('.error-summary')).toHaveCount(0);
  await page.goto(solutionURL);
  await link('Edit assessment').click();
  await expect(page.locator('[name=option]')).toBeVisible();
  await expect(page.locator('[name=option] option')).not.toHaveCount(0);
  const candidate=await page.locator('[name=option] option').evaluateAll(opts=>opts.find(o=>o.value)?.value);
  await fields({option:candidate,requirements:'Review security and demonstrate the checklist for ten releases.',catalog_analysis:'Inventory, alternatives and existing initiatives examined.',conclusion:'ADAPT',comparison_years:'1'});
  for(const name of await page.locator('textarea[name$="_conclusion"],textarea[name$="_evidence"]').evaluateAll(nodes=>nodes.map(n=>n.name))) {
    await fields({[name]:'Inventory, capacity, cost and risks analyzed. The SSDP sample and indicators will verify the result.'});
  }
  await button('Save').click(); await page.goto(solutionURL); await button('Consolidate assessment').click();
  await page.getByRole('link',{name:/^(Choose the solution|Change the choice)$/}).click();
  await expect(page.locator('[name=option]')).toBeVisible();
  await expect(page.locator('[name=option] option')).not.toHaveCount(0);
  const option=await page.locator('[name=option] option').evaluateAll(opts=>opts.find(o=>o.value)?.value);
  await fields({option,reason:'Alternative reviewed and kept for the SSDP sample; decision documented in the fictitious plan.'});
  await button('Save').click(); await shot('Solution choice revalidated with justification');
  await page.goto(planningURL('resources'));
  const envelopes=page.locator('#group-resource-envelope details');
  for(let i=0;i<await envelopes.count();i++) {
    await (await reveal(envelopes.nth(i).getByRole('link',{name:/^Edit:/,includeHidden:true}))).click();
    await fields({available_budget:'200000',available_person_days:'200',assumptions:'Capacity and budget increased for this review simulation, subject to independent approval.'});
    await button('Save').click(); await shot('Budget and capacity limits revised for deliberation');
  }
  await page.goto(planningURL('approvals'));
  await page.locator('#recorder-plan').selectOption(setup.approver); await button('Submit for approval').click();
  await shot('Revision submitted to an independent approver');
  names.planner=setup.planningReviewer; roles.planner='Independent planning approver';
  await as('planner');
  for(let gate=0;gate<2;gate++) {
    await link('Register deliberation').click();
    await fields({outcome:'APPROVED',reference:`GRC-${setup.run}-${gate}`,decided_on:setup.today,opinion:'Approved after independent review; fictitious decision.'});
    await page.locator('[name=evidence]').setInputFiles(`${out}/downloads/decision.pdf`);
    await button('Save').click(); await shot(`Independent deliberation ${gate+1}`);
  }
  await as('bruno'); await page.goto(planningURL('approvals')); await a11y('planning');
  await page.goto(riskURL()); await expect(page.locator('#risk-planning')).toContainText('Authorized planning');
  await page.goto(`/manage/management/compliance/baselines/${state.baseline}/`); await button('Enable revision').click();
  await expect(page.locator('.ui-alert-success')).toContainText('activated');
  await shot('New baseline activated after planning approval');
  await reviewCopiedProcedure();
  setup.campaignCreate=`/manage/management/compliance/programs/${setup.program}/campaigns/create/?control=${setup.control}`;
  await shot('Look up the effective control','Authenticated lookup to identify the control, without mutation.',{kind:'API preparation',method:'API GET',expected:'TDA-06 from the new baseline',observed:tda.id});
}

async function reviewCopiedProcedure() {
  // Changing execution to local requires fresh approval of the inherited procedure.
  await page.goto(`/manage/management/compliance/baselines/${state.baseline}/?q=TDA-06`);
  const row=page.locator('#baseline-controls tbody tr').filter({hasText:'TDA-06'});
  const pending=row.getByRole('link',{name:/Verify control design and operation.*Pending revision/});
  if(!await pending.isVisible()) await row.getByRole('button',{name:/More actions/}).click();
  await pending.click();
  await fields({name:`SSDP release evidence ${setup.run}`,objective:'Check the checklist and security approval in releases V01 to V10.',procedure:'Examine V01, V02, V03, V04, V05, V06, V07, V08, V09 and V10; record any missing checklist or approval.',expected_result:'10/10 releases with checklist and approval by an independent person.'});
  await button('Save draft').click();
  await expect(page).toHaveURL(/\/tests\/[\w-]+\/revisions\/(\?.*)?$/);
  const procedureURL=page.url();
  const submit=page.locator('form').filter({has:page.locator('[name=action][value=submit]')});
  await submit.locator('[name=reviewer]').selectOption(setup.carla);
  await submitAndWait(submit.getByRole('button',{name:'Commit procedure',exact:true}));
  await expect(button('Commit procedure')).toHaveCount(0);
  await expect(page.locator('main')).not.toContainText('Unable to complete the request');
  await expect(page.locator('main h1')).toContainText('Procedure');
  await expect(page.getByRole('heading',{name:/^Revision .* · In review$/})).toBeVisible();
  await shot('SSDP procedure of the new baseline submitted for review');
  await as('carla');await page.goto(procedureURL);await button('Approving procedure').click();
  await expect(page.locator('main')).toContainText('Approved');await shot('Procedure approved by the independent second line');
  await as('bruno');
}
async function externalDecision(reference, rejectMissing=false) {
  await page.goto(`/manage/management/risks/${setup.risk}/treatment/`);
  await page.locator('#treatment-send').evaluate(el=>{el.open=true;});
  let form=page.locator('form').filter({has:page.locator('[name=action][value=send]')});
  await fields({authority:'Simulated committee',reference,sent_on:setup.today,expected_on:setup.today},form);
  await submitAndWait(form.getByRole('button',{name:'Register submission',exact:true}));
  await expect(page.getByText('Register return',{exact:true})).toHaveCount(0);
  await as('diego');
  await page.goto(`/manage/management/risks/${setup.risk}/treatment/`);
  await page.getByText('Register return',{exact:true}).first().click();
  form=page.locator('form').filter({has:page.locator('[name=action][value=return]')}).first();
  await fields({outcome:'APPROVED',decided_on:setup.today,notes:'Fictitious decision on the current treatment.'},form);
  if(rejectMissing) {
    await submitAndWait(form.getByRole('button',{name:'Record the decision received',exact:true}));
    await expect(page.locator('main')).toContainText('PDF'); await shot('Exception: approved external decision without PDF rejected');
    await page.getByText('Register return',{exact:true}).first().click();
    form=page.locator('form').filter({has:page.locator('[name=action][value=return]')}).first();
    await fields({outcome:'APPROVED',decided_on:setup.today,notes:'Fictitious decision with PDF.'},form);
  }
  await form.locator('[name=document]').setInputFiles(`${out}/downloads/decision.pdf`);
  await submitAndWait(form.getByRole('button',{name:'Record the decision received',exact:true}));
  await expect(link('Download decision').first()).toBeVisible();
  await shot('External decision recorded with PDF, without sending to third parties');
  await as('bruno');
}
async function mitigation() {
  await as('bruno'); await externalDecision(`DEC-${setup.run}`,true);
  await page.goto(riskURL()); await link('Edit').click(); await fields({status:'TREATING',rationale:'Begin treatment after independent external approval and authorization by the current plan.'}); await button('Save').click();
  await expect(page).toHaveURL(url=>url.pathname===riskURL()); await shot('Risk enters treatment with current planning and decision');
  await page.goto(`/manage/management/risks/${setup.risk}/treatment/`);
  await page.getByText('Register mitigation action',{exact:true}).click();
  const form=page.locator('form').filter({has:page.locator('[name=action][value=task]')});
  const title=`Review ten releases ${setup.run}`;
  await fields({title,description:'Apply the checklist and security approval.',assignee:setup.diego,due_date:setup.due},form);
  await submitAndWait(form.getByRole('button',{name:'Create action',exact:true})); await shot('Mitigation created and assigned to the executor'); const taskURL=await page.getByRole('link').filter({hasText:title}).getAttribute('href');
  await as('diego'); await page.goto(taskURL); await expect(button('Start/resume')).toHaveCount(0);
  await expect(page.locator('.content-heading')).toContainText('To do');
  await expect(page.locator('.ui-alert-danger,.ui-alert-warning').first()).toContainText('external decision'); await shot('Exception: new mitigation invalidates the earlier decision');
  await as('bruno'); await externalDecision(`DEC-${setup.run}-CURRENT`);
  await as('diego'); await page.goto(taskURL); await button('Start/resume').click(); await a11y('mitigation');
  await page.getByText('Finish',{exact:true}).click();
  const completion=page.locator('form').filter({has:page.getByRole('button',{name:'Confirm finish',exact:true})});
  await fields({justification:'V01-V10 reviewed with checklist and approval; evidence attached.'},completion);
  await completion.locator('[name=evidence]').setInputFiles({name:'mitigation.txt',mimeType:'text/plain',buffer:Buffer.from('FICTITIOUS: V01-V10 review completed.')});
  await submitAndWait(completion.getByRole('button',{name:'Confirm finish',exact:true}));
  await expect(page.locator('.content-heading')).toContainText('Completed'); await shot('Mitigation completed with evidence');
}
async function downloadComplianceReports() {
  await as('carla'); await page.goto(setup.reports);
  const campaign=state.campaignURL.split('?')[0].split('/').at(-2);
  const reports=[];let url='/api/v1/management/compliance/reports/';
  while(url) {const response=await page.request.get(url);expect(response.status()).toBe(200);const payload=await response.json();reports.push(...payload.results.filter(r=>r.campaign===campaign));url=payload.next;}
  expect(reports.length).toBe(2);
  for(const report of reports) {
    await page.goto(setup.reports);
    const download=page.locator(`#report-results a[href*="/${report.id}/download/"]`);
    await expect.poll(async()=>{await page.reload();return await download.count();},{timeout:90000,intervals:[1000,2000]}).toBe(1);
    await saveBrowserExport(download,`${out}/downloads/ssdp-${report.id}.${report.format.toLowerCase()}`);
    state.reports.push(report.id);
  }
  await page.goto(setup.reports);
  await shot('SSDP PDF and CSV generated and files preserved');
}
async function closeRiskAndRoles() {
  await as('bruno'); await page.goto(riskURL()); await link('Edit').click();
  await fields({status:'MONITORING',residual_probability:'2',residual_impact:'3',rationale:'New SSDP sample approved; residual risk reassessed separately.'}); await button('Save').click();
  await shot('Independent residual assessment: 2 × 3 = 6');
  await link('Edit').click(); await fields({status:'CLOSED',rationale:''}); await button('Save').click();
  await expect(page.locator('main')).toContainText('Justify'); await shot('Exception: closure without justification rejected');
  await fields({rationale:'Treatment completed and new SSDP assessment approved; simulated closure.'}); await button('Save').click();
  await expect(page.locator('.content-heading')).toContainText('Closed'); await shot('Risk closed with history preserved');
  for(const user of ['hugo.auditor','iris.leitora','katia.tic','fabio.fiscal','admin.local']) {
    await as(user); const read=await page.goto(riskURL()); const status=read.status();
    expect(status).toBe(user==='admin.local'?404:200); await shot('Read by role','',{expected:status,observed:status});
    const edit=await page.goto(riskURL()+'edit/');expect(edit.status()).toBe(403);await shot('Direct edit rejected by role','',{expected:403,observed:edit.status()});
  }
  // Incompatible roles are tested through the real login form, without creating a session.
  const ctx=await browser.newContext({baseURL:setup.baseURL}); const tab=await ctx.newPage();
  await login(tab,'lucia.inconsistente'); await expect(tab).toHaveURL(/account\/login/); const previous={page,actor}; page=tab;actor='lucia.inconsistente';await shot('Exception: login with incompatible roles rejected');page=previous.page;actor=previous.actor; await ctx.close();
}
(async()=>{
  fs.mkdirSync(`${out}/screenshots`,{recursive:true}); browser=engine==='webkit'&&process.env.PLAYWRIGHT_WEBKIT_WS_ENDPOINT?await webkit.connect(process.env.PLAYWRIGHT_WEBKIT_WS_ENDPOINT):await ({chromium,firefox,webkit}[engine]).launch();
  try {
    await prepareRiskAndPlanning(); await mitigation(); await as('bruno'); await ssdp();
    await downloadComplianceReports(); await as('carla'); await externalAudit();
    await as('bruno'); await externalDecision(`DEC-${setup.run}-EXTERNAL`);
    await as('diego'); await page.goto(state.externalFindingURL);
    const completion=page.locator('form[action*="/move/COMPLETED/"]');
    await fields({title:'Procedure and schedule',completion_notes:'Schedule and owners documented.'},completion); await file('file','FICTITIOUS: SSDP schedule and owners defined.',completion); await concludeAction(completion);
    await shot('External action completed after administrative closure');
    await grcReport(false);
    await closeRiskAndRoles();
    await grcReport(true);
    expect(fs.existsSync(path.join(out,'server-errors.jsonl')),'HTTP 500 responses must be investigated').toBe(false);
    fs.writeFileSync(`${out}/state.json`,JSON.stringify(state,null,2));
  } catch(error) {
    if(page) await shot('Script failure','',{error:error.message}).catch(captureError=>console.error(captureError));
    throw error;
  } finally {
    fs.writeFileSync(`${out}/state.json`,JSON.stringify(state,null,2));
    for(const [actor,entry]of contexts)await entry.context.tracing.stop({path:`${out}/trace-${actor}.zip`});
    await browser.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});

async function grcReport(corrected) {
  await as('bruno');
  if(corrected) {
    await page.goto(state.grcURL); await button('Create corrected version').click();
  } else {
    await page.goto(riskURL());
    if(await button('Include in organizational management').count())await button('Include in organizational management').click();
    await page.goto('/manage/management/grc-reports/create/');
    await fields({period_start:setup.today,period_end:setup.today,as_of:setup.today,due_date:setup.due,recipients:`Simulated committee ${setup.run}`});
  }
  await button('Save and preview').click(); await expect(page).toHaveURL(/\/grc-reports\/[\da-f-]{36}\//); const reportURL=page.url();
  if(!corrected) state.grcURL=reportURL;
  const reportId = new URL(reportURL).pathname.split('/').filter(Boolean).at(-1);
  state.grcReports.push(reportId);
  await a11y('report');
  await page.locator('[name=reviewer]').selectOption(setup.diego); await button('Submit for review').click();
  await as('diego'); await page.goto(reportURL);
  if(!corrected) {
    await page.locator('[name=notes]').fill('Detail the SSDP sample and treatment status.'); await button('Return for adjustments').click();
    await shot('Report returned by the independent reviewer');
    await as('bruno'); await page.goto(reportURL); await link('Edit details').click();
    await fields({recipients:`Simulated committee ${setup.run} — after review`}); await button('Save and preview').click();
    await page.locator('[name=reviewer]').selectOption(setup.diego); await button('Submit for review').click();
    await as('diego'); await page.goto(reportURL);
  }
  await button('Validate report').click();
  await expect.poll(async()=>{
    const response = await page.request.get(`/api/v1/management/grc-reports/${reportId}/`);
    expect(response.status()).toBe(200);
    return (await response.json()).generation_state;
  },{timeout:90000,intervals:[1000,2000]}).toBe('READY');
  for(const ext of ['PDF','CSV']) {
    await page.goto(reportURL);
    if(!await link(`Download ${ext}`).isVisible())await button('Export report').click();
    await saveBrowserExport(link(`Download ${ext}`),`${out}/downloads/risks-${corrected?'v2':'v1'}.${ext.toLowerCase()}`);
  }
  await page.goto(reportURL);
  const csv=fs.readFileSync(`${out}/downloads/risks-${corrected?'v2':'v1'}.csv`,'utf8');
  const row=csv.split('\n').find(line=>line.includes(setup.riskCode));
  expect(row).toBeTruthy();expect(row).toContain(corrected?'Closed':'Under treatment');
  await shot(corrected?'Corrected version generated with the risk closed':'Report validated and files generated with the risk under treatment');
  if(corrected) {
    await page.goto(state.grcURL);
    if(!await link('Download CSV').isVisible())await button('Export report').click();
    const response=await page.request.get(await link('Download CSV').getAttribute('href'));
    expect((await response.body()).toString()).toBe(fs.readFileSync(`${out}/downloads/risks-v1.csv`,'utf8'));
    await shot('Earlier version preserved after the new assessment');
  }
}
