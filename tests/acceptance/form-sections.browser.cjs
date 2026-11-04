const fs = require('node:fs');
const { chromium, firefox, webkit, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

(async () => {
  for (const [name, engine] of Object.entries({ chromium, firefox, webkit })) {
    const browser = await engine.launch();
    try {
      const context = await browser.newContext();
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route('http://frontend.test/**', route => {
        const pathname = new URL(route.request().url()).pathname;
        const path = pathname === '/jsi18n/' ? '/fixtures/javascript-catalog.js'
          : pathname.startsWith('/static/') ? `/app${pathname}` : `/fixtures/${pathname.slice(1)}`;
        return fs.existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404, body: '' });
      });
      const go = async (fixture, hash = '') => {
        const url = `http://frontend.test/${fixture}.html`;
        // A fragment-only navigation would reuse the previous document, including a POST response.
        if (page.url().split('#')[0] === url) await page.goto('about:blank');
        await page.goto(`${url}${hash}`);
      };
      const links = page.locator('[data-form-sections-nav] a');
      const visibleSections = page.locator('.form-sections-layout-main > .form-section:visible');
      const data = () => page.locator('form[data-track-unsaved]').evaluate(form => [...new FormData(form)]);
      for (const width of [320, 768, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        for (const fixture of ['GovernanceDecisionForm', 'ServiceForm', 'ITProcessForm', 'ContractForm',
          'PlanningCycleForm', 'AccessRoleForm', 'GLPIConnectionForm', 'ProjectForm', 'TaskForm', 'GroupForm', 'ChangeAssessmentForm',
          'prefixed', 'PlanningImprovementProposal']) {
          await go(fixture);
          const before = await data();
          const count = await links.count();
          expect(count, fixture).toBeGreaterThan(1);
          await expect(visibleSections).toHaveCount(1);
          await expect(links.first()).toHaveAttribute('aria-current', 'location');
          for (let index = 0; index < count; index++) {
            const link = links.nth(index);
            await link.click();
            await expect(link).toHaveAttribute('aria-current', 'location');
            await expect(visibleSections).toHaveCount(1);
            const heading = page.locator(await link.getAttribute('href'));
            await expect(heading).toBeVisible();
            await expect(visibleSections.locator('.form-field').first()).toBeVisible();
            expect(await data(), `${fixture}: section switch retains all values`).toEqual(before);
            expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
              `${fixture}: overflow at ${width}`).toBe(true);
          }
          await links.first().click();
          await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
          await expect(links.first()).toHaveAttribute('aria-current', 'location');
        }
      }

      await go('GovernanceDecisionForm');
      await page.locator('#id_reference').fill('CGTIC-2026-01');
      await links.nth(1).focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('#id_decision_section')).toBeFocused();
      await page.keyboard.press('Tab');
      await expect(page.locator('#id_decision')).toBeFocused();
      await page.locator('#id_decision').fill('Preserve decisions while navigating.');
      await expect(page.locator('#id_reference')).toBeHidden();
      await links.first().click();
      await expect(page.locator('#id_reference')).toHaveValue('CGTIC-2026-01');
      expect(Object.fromEntries(await data()).decision).toBe('Preserve decisions while navigating.');
      // The real submit payload includes controls in every hidden section.
      await page.route('**/GovernanceDecisionForm.html', route => route.request().method() === 'POST'
        ? route.fulfill({ body: 'Saved' }) : route.fallback());
      const posted = page.waitForRequest(request => request.method() === 'POST');
      await page.locator('form[data-track-unsaved] button[type=submit]').click();
      const payload = (await posted).postData();
      expect(payload).toContain('CGTIC-2026-01');
      expect(payload).toContain('Preserve decisions while navigating.');

      await go('GovernanceDecisionForm', '#id_due_date');
      await expect(page.locator('#id_due_date')).toBeVisible();
      await links.first().click();
      await page.goBack();
      await expect(page.locator('#id_due_date')).toBeVisible();
      await go('GovernanceDecisionForm', '#bad%escape');
      await expect(visibleSections).toHaveCount(1);

      await go('errors');
      await page.locator('[data-error-summary] a[href="#id_evidence_url"]').click();
      await expect(page.locator('#id_evidence_url')).toBeFocused();
      await expect(links.last()).toHaveAttribute('aria-current', 'location');
      await expect(page.locator('#id_reference')).toBeHidden();
      await go('later-error');
      await expect(page.locator('#id_evidence_url')).toBeVisible();
      await expect(links.last()).toHaveAttribute('aria-current', 'location');

      await go('GovernanceDecisionForm');
      await links.last().click();
      await page.locator('form[data-track-unsaved]').evaluate(form => { form.noValidate = false; });
      await page.locator('form[data-track-unsaved] button[type=submit]').click();
      await expect(page.locator('#id_reference')).toBeFocused();
      await expect(visibleSections).toHaveCount(1);

      // The menu marks the tabs holding mandatory fields, and the rules that depend on a choice show when chosen.
      for (const [fixture, prefix] of [['ChangeAssessmentForm', ''], ['prefixed-change', 'chg-']]) {
        await go(fixture);
        const mandatory = links.locator('.field-required[aria-label="contains mandatory fields"]');
        await expect(mandatory).toHaveCount(await links.count());
        await expect(links.locator('.ui-badge')).toHaveCount(0);
        const mark = (name) => page.locator(`[data-field-name="${name}"] [data-required-mark]`);
        const choose = (value) => page.locator(`#id_${prefix}operational_class`).selectOption(value);
        await links.nth(1).click();
        for (const name of ['emergency_reason', 'review_due', 'policy']) await expect(mark(name)).toBeHidden();
        await choose('EMERGENCY');
        for (const name of ['emergency_reason', 'review_due']) await expect(mark(name)).toBeVisible();
        await expect(mark('policy')).toBeHidden();
        await expect(page.locator(`#id_${prefix}emergency_reason`)).toHaveAttribute('aria-required', 'true');
        await choose('STANDARD');
        await expect(mark('policy')).toBeVisible();
        await expect(mark('emergency_reason')).toBeHidden();
        await expect(page.locator(`#id_${prefix}emergency_reason`)).toHaveAttribute('aria-required', 'false');
        await choose('NORMAL');
        await expect(mark('policy')).toBeHidden();
      }
      // A refused submit names the tabs with failures, in the menu, before the user opens any.
      await go('change-errors');
      await expect(links.filter({ hasText: 'Scope and responsibility' }).locator('.ui-badge')).toHaveText('Error');
      await expect(links.filter({ hasText: 'Identification' }).locator('.ui-badge')).toHaveCount(0);
      await expect(page.locator('.form-sections-layout-main > .form-section:visible .ui-error').first()).toBeVisible();
      if (name === 'chromium') {
        for (const fixture of ['ChangeAssessmentForm', 'change-errors', 'PlanningImprovementProposal']) {
          await go(fixture);
          const accessibility = await new AxeBuilder({ page }).include('.form-panel')
            .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
          expect(accessibility.violations, fixture).toEqual([]);
        }
      }

      // Replacing a form through HTMX initializes the new menu without stale handlers.
      await go('GovernanceDecisionForm');
      await page.locator('.form-sections-layout').evaluate(layout => {
        const replacement = layout.cloneNode(true);
        replacement.removeAttribute('data-section-navigation');
        replacement.querySelector('[data-form-sections-nav]').removeAttribute('data-enhanced');
        layout.replaceWith(replacement);
        document.dispatchEvent(new CustomEvent('htmx:load', { detail: { elt: replacement } }));
      });
      await links.nth(1).click();
      await expect(page.locator('#id_decision')).toBeVisible();
      await expect(visibleSections).toHaveCount(1);

      for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await go('GovernanceDecisionForm');
        await page.emulateMedia({ reducedMotion: 'reduce' });
        for (let index = 0; index < await links.count(); index++) {
          await links.nth(index).click();
          if (name === 'chromium') {
            await page.screenshot({ path: `/screenshots/form-section-${width}-${index}.png`, fullPage: true, animations: 'disabled' });
            const accessibility = await new AxeBuilder({ page }).include('.form-panel')
              .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
            expect(accessibility.violations).toEqual([]);
          }
        }
        await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        await links.first().click();
        await expect(page.locator('#id_reference')).toBeVisible();
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      }

      // Failure to load the enhancement keeps the entire form usable.
      await page.route('**/js/form-sections.js', route => route.abort());
      await go('GovernanceDecisionForm');
      await expect(visibleSections).toHaveCount(4);
      await links.last().click();
      await expect(page.locator('details.form-section')).toHaveAttribute('open', '');
      await expect(page.locator('#id_evidence_url')).toBeVisible();
      expect(errors).toEqual([]);
      console.log(`${name}: 12 forms, section visibility, mandatory marks, keyboard, validation, payload, fragments, HTMX and responsive checks passed`);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exit(1); });
