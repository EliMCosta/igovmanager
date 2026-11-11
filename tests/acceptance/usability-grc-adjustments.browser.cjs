const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

(async () => {
  const data = JSON.parse(fs.readFileSync(0, 'utf8'));
  const browser = await chromium.launch();
  const results = { status: 'RUNNING', surfaces: [], interactions: [] };
  const messages = {
    en: {noAction:'No action is registered for this treatment', review:'Assessments awaiting my review', history:'All campaigns and history'},
    'en-GB': {noAction:'No action is registered for this treatment', review:'Assessments awaiting my review', history:'All campaigns and history'},
    'pt-BR': {noAction:'Não há ação cadastrada para este tratamento', review:'Avaliações aguardando minha revisão', history:'Todas as campanhas e histórico'},
    es: {noAction:'No hay ninguna acción registrada para este tratamiento', review:'Evaluaciones pendientes de mi revisión', history:'Todas las campañas e historial'},
  };
  async function context(role, locale) {
    const ctx = await browser.newContext({baseURL:data.baseURL, locale, reducedMotion:'reduce'});
    await ctx.addCookies([{name:'sessionid', value:data.sessions[role], url:data.baseURL}]);
    return ctx;
  }
  try {
    for (const locale of Object.keys(messages)) {
      const owner = await context('owner', locale);
      const planner = await context('planner', locale);
      const assessor = await context('assessor', locale);
      const reviewer = await context('reviewer', locale);
      const pages = [
        ['governance', owner, data.governance], ['decision', owner, data.decision],
        ['risk', owner, data.risk], ['treatment', owner, data.treatment],
        ['planning', planner, data.planning], ['compliance', assessor, data.dashboard],
        ['program', owner, data.program], ['campaigns', assessor, data.campaigns],
      ];
      for (const [name, ctx, url] of pages) {
        const page = await ctx.newPage();
        const response = await page.goto(url);
        expect(response.status(), `${locale}/${name}`).toBe(200);
        if (name === 'decision') {
          const cancelOuter = page.locator('details:has(details:has(#decision-cancel-reason)) > summary');
          const cancel = page.locator('details[data-destructive]:has(#decision-cancel-reason) > summary');
          await cancelOuter.click();
          await cancel.click();
          await expect(page.locator('#decision-cancel-reason')).toBeVisible();
          await cancel.click();
          await cancelOuter.click();
          await page.locator('details:has(#decision-evidence-url) > summary').click();
          await expect(page.locator('#decision-evidence-url')).toBeVisible();
        }
        if (name === 'treatment') {
          await expect(page.getByText(messages[locale].noAction, {exact:false})).toBeVisible();
          await page.locator('a[href="#treatment-add-action"]').click();
          await expect(page.locator('#treatment-add-action')).toHaveAttribute('open', '');
          await expect(page.locator('#treatment-add-action form')).toBeVisible();
          const summary = page.locator('[data-grc-dependencies] > summary').first();
          await summary.focus();
          await page.keyboard.press('Enter');
          await expect(summary.locator('..')).toHaveAttribute('open', '');
        }
        if (name === 'compliance') await expect(page.getByText(messages[locale].review, {exact:true})).toBeVisible();
        if (name === 'campaigns') await expect(page.getByText(messages[locale].history, {exact:true})).toBeVisible();
        for (const width of [1440, 768, 390]) {
          await page.setViewportSize({width, height:900});
          await page.evaluate(() => scrollTo({top: 0, behavior: 'instant'}));
          const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
          expect(overflow, `${locale}/${name}/${width} overflows`).toBe(false);
          const audit = await new AxeBuilder({page}).include('main').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
          expect(audit.violations, `${locale}/${name}/${width}`).toEqual([]);
          await page.screenshot({path:`/screenshots/${locale}-${name}-${width}.png`,fullPage:true});
          results.surfaces.push({locale, name, width, axeViolations:audit.violations.length});
        }
        await page.evaluate(() => document.documentElement.style.setProperty('font-size','200%','important'));
        const enlarged = await page.evaluate(() => ({
          fits: document.documentElement.scrollWidth <= innerWidth + 1,
          overflowing: [...document.querySelectorAll('body *')].filter(el => {
            const box = el.getBoundingClientRect();
            return box.width && !el.closest('.sidebar') && el.checkVisibility() && (box.right > innerWidth + 1 || el.scrollWidth > el.clientWidth + 2);
          }).slice(0, 30).map(el => ({tag:el.tagName, id:el.id, cls:String(el.className), text:el.textContent.trim().slice(0,50), right:el.getBoundingClientRect().right, scroll:el.scrollWidth, client:el.clientWidth}))
        }));
        if (!enlarged.fits) {
          await page.screenshot({path:`/screenshots/failure-${locale}-${name}-text200.png`,fullPage:true});
        }
        expect(enlarged.fits, `${locale}/${name}/200% ${JSON.stringify(enlarged.overflowing)}`).toBe(true);
        await page.screenshot({path:`/screenshots/${locale}-${name}-text200.png`,fullPage:true});
        await page.close();
      }
      await Promise.all([owner.close(), planner.close(), assessor.close(), reviewer.close()]);
    }
    // Submit through the UI with no mitigation action, then let another manager record a return.
    const owner = await context('owner', 'en');
    const page = await owner.newPage();
    await page.goto(data.treatment);
    await page.locator('#id_authority').fill('Committee');
    await page.locator('#id_reference').fill('UX-REFERENCE');
    await page.locator('#id_sent_on').fill(data.today);
    await page.locator('#id_expected_on').fill(data.today);
    await Promise.all([page.waitForNavigation(), page.getByRole('button',{name:'Register submission'}).click()]);
    await expect(page.locator('main')).toContainText('awaiting external return');
    await page.screenshot({path:'/screenshots/handoff-owner.png', fullPage:true});
    const reviewer = await context('reviewer', 'en');
    const review = await reviewer.newPage();
    await review.goto(data.treatment);
    const details = review.locator('[id^="referral-return-"]');
    await details.locator('summary').click();
    await details.locator('select[name="outcome"]').selectOption('RETURNED');
    await details.locator('input[name="decided_on"]').fill(data.today);
    await details.locator('textarea[name="notes"]').fill('Please clarify the response.');
    await Promise.all([review.waitForNavigation(), details.getByRole('button',{name:'Record the decision received'}).click()]);
    await expect(review.locator('main')).toContainText('Please clarify the response.');
    await review.screenshot({path:'/screenshots/handoff-reviewer.png', fullPage:true});
    results.interactions.push('Owner sent treatment without actions; another risk manager recorded the return.');
    await owner.close(); await reviewer.close();
    results.status = 'PASSED';
  } catch (error) {
    results.error = error.message;
    throw error;
  } finally {
    fs.writeFileSync('/screenshots/results.json', JSON.stringify(results,null,2));
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
