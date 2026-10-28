const {chromium,firefox,webkit,expect}=require('@playwright/test');
const fs=require('node:fs');const data=JSON.parse(fs.readFileSync(0,'utf8'));
(async()=>{
 const engine={chromium,firefox,webkit}[data.engine];const endpoint=process.env[`PLAYWRIGHT_${data.engine.toUpperCase()}_WS_ENDPOINT`];
 const browser=endpoint?await engine.connect(endpoint):await engine.launch();
 const context=await browser.newContext({baseURL:data.base,viewport:{width:1440,height:1000},locale:'pt-BR',reducedMotion:'reduce'});
 await context.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
 const page=await context.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));let applies=0;
 page.on('request',request=>{if(request.url().includes('/gantt/apply/'))applies++});
 try{
  const target=new URL(data.path,data.base);target.searchParams.set('q',data.query);
  expect((await page.goto(target.href)).status()).toBe(200);
  const toolbar=page.locator('[data-gantt-editor-toolbar]');const dataURL=await toolbar.getAttribute('data-data-url');
  const getState=async()=>{const r=await page.request.get(dataURL);expect(r.status()).toBe(200);return r.json()};
  const before=await getState();const visibleIds=await page.locator('[data-gantt-row]').evaluateAll(nodes=>nodes.map(node=>node.dataset.ganttRow));
  await page.locator('[data-gantt-edit]').click();
  await page.screenshot({path:`${data.artifacts}/01-before.png`,fullPage:true});
  const [previewResponse]=await Promise.all([page.waitForResponse(r=>r.url().includes('/gantt/simulate/')&&r.request().method()==='POST'),page.locator('[data-gantt-recalculate]').click()]);
  expect(previewResponse.status()).toBe(200);const preview=await previewResponse.json();expect(preview.conflicts).toEqual([]);
  expect(preview.changes.map(c=>c.id).sort()).toEqual(data.expected_ids);
  const outside=preview.changes.filter(c=>!visibleIds.includes(c.id));expect(outside.length).toBeGreaterThan(0);
  await expect(page.locator('[data-gantt-editor-message]')).toContainText(`${preview.changes.length} itens seriam alterados. Revise antes de aplicar.`);
  expect(applies).toBe(0);
  const afterCalculation=await getState();expect(afterCalculation.version).toBe(before.version);expect(afterCalculation.tasks).toEqual(before.tasks);
  await page.screenshot({path:`${data.artifacts}/02-calculated.png`,fullPage:true});
  const [reviewResponse]=await Promise.all([page.waitForResponse(r=>r.url().includes('/gantt/simulate/')&&r.request().method()==='POST'),page.locator('[data-gantt-review]').click()]);
  expect(reviewResponse.status()).toBe(200);const review=await reviewResponse.json();expect(review.conflicts).toEqual([]);expect(review.changes).toEqual(preview.changes);
  const dialog=page.getByRole('dialog');await expect(dialog).toBeVisible();await expect(dialog).toContainText(`${review.changes.length} itens afetados.`);
  await expect(dialog).toContainText('itens fora dos filtros atuais');await expect(dialog.locator('tbody tr')).toHaveCount(review.changes.length);
  for(const change of review.changes){await expect(dialog).toContainText(change.title);expect(change.before.start!==change.after.start||change.before.end!==change.after.end).toBe(true)}
  const afterReview=await getState();expect(afterReview.tasks).toEqual(before.tasks);expect(afterReview.version).toBe(before.version);expect(applies).toBe(0);
  await page.screenshot({path:`${data.artifacts}/03-review.png`,fullPage:true});
  const [applyResponse]=await Promise.all([page.waitForResponse(r=>r.url().includes('/gantt/apply/')&&r.request().method()==='POST'),dialog.getByRole('button',{name:'Aplicar todas as alterações',exact:true}).click()]);
  // Applying reloads the page immediately; reconcile the committed state after that navigation.
  expect(applyResponse.status()).toBe(200);
  await expect(page.locator('[data-gantt-edit]')).toBeVisible();expect(applies).toBe(1);
  expect(new URL(page.url()).searchParams.get('q')).toBe(data.query);
  const after=await getState();expect(after.version).not.toBe(before.version);
  for(const change of review.changes){const task=after.tasks.find(t=>t.id===change.id);expect([task.start,task.end]).toEqual([change.after.start,change.after.end])}
  await page.reload();await expect(page.locator('[data-gantt-edit]')).toBeVisible();const persisted=await getState();expect(persisted.tasks).toEqual(after.tasks);
  await page.screenshot({path:`${data.artifacts}/04-applied-and-reloaded.png`,fullPage:true});
  // An immediate second recalculation must be a no-op, with no second application.
  await page.locator('[data-gantt-edit]').click();
  const [repeatResponse]=await Promise.all([page.waitForResponse(r=>r.url().includes('/gantt/simulate/')&&r.request().method()==='POST'),page.locator('[data-gantt-recalculate]').click()]);
  expect(repeatResponse.status()).toBe(200);expect((await repeatResponse.json()).changes).toEqual([]);
  await expect(page.locator('[data-gantt-editor-message]')).toContainText('O cronograma já está atualizado. Nenhum item precisa ser alterado.');
  await expect(page.locator('[data-gantt-review]')).toBeDisabled();expect(applies).toBe(1);
  await page.screenshot({path:`${data.artifacts}/05-recalculated-after-apply.png`,fullPage:true});expect(errors).toEqual([]);
  fs.writeFileSync(`${data.artifacts}/browser-results.json`,JSON.stringify({engine:data.engine,base:data.base,affected:review.changes.length,outside_current_filters:outside.length,visible_ids:visibleIds,reviewed_changes:review.changes,apply_requests:applies,preview_did_not_persist:true,review_did_not_persist:true,reload_confirmed:true,second_recalculation_changes:0,javascript_errors:errors},null,2));
 }finally{await browser.close()}
})().catch(error=>{console.error(error.stack);process.exit(1)});
