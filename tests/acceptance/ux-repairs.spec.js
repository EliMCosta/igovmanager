const { expect, test } = require('@playwright/test');
const { login, setLanguage: language, submitAndWait } = require('./helpers');

// The language choice is saved on bruno's profile; restore it so later specs keep English.
test.afterEach(async ({ page }) => {
  const preferences = page.locator('[data-preferences]');
  if (!(await preferences.count())) return;
  await language(page, 'en');
});

test('Enter submits public search and login', async ({ page }) => {
  await page.goto('/');
  await page.locator('#home-service-search').fill('portal');
  await page.locator('#home-service-search').press('Enter');
  await expect(page).toHaveURL(/\/services\/\?q=portal/);
  await page.goto('/account/login/');
  await page.locator('[name=username]').fill('bruno.governanca');
  await page.locator('[name=password]').fill(process.env.ACCEPTANCE_PASSWORD || 'GovTicDemo!2026');
  await page.locator('[name=password]').press('Enter');
  await expect(page).toHaveURL(/\/manage\/tasks\//);
});

for (const code of ['en', 'pt-br', 'es']) {
  for (const width of [1440, 390]) {
    test(`task assignment search and keyboard filters ${code} ${width}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 1000 });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await login(page, 'bruno.governanca');
      await language(page, code);
      await page.goto('/manage/tasks/create/');
      const requirement = page.locator('details.form-section').filter({ has: page.locator('select[name=required_capability]') });
      await expect(requirement).not.toHaveAttribute('open', '');
      const requirementId = await requirement.locator(':scope > summary').getAttribute('id');
      const requirementLink = page.locator(`[data-form-sections-nav] a[href="#${requirementId}"]`);
      await requirementLink.focus();
      await page.keyboard.press('Enter');
      await expect(requirement).toHaveAttribute('open', '');
      const select = requirement.locator('select[name=required_capability]');
      const choices = await select.locator('option').count();
      expect(choices).toBeGreaterThan(100);
      const option = select.locator('option[value="governance.release_execution.approve"]');
      const label = await option.textContent();
      expect(label).not.toContain('governance.');
      const query = requirement.locator('[data-searchable-query]');
      const picker = requirement.locator('[data-select-picker]');
      await expect(picker).toBeVisible();
      await picker.click();
      await expect(requirement.locator('.ts-control input')).toHaveCount(1);
      await query.fill(label);
      expect(await requirement.locator('.ts-dropdown [data-selectable]').count()).toBeLessThan(choices);
      await requirement.locator('.ts-dropdown [data-value="governance.release_execution.approve"]').click();
      await query.fill('zz-no-matching-permission');
      await expect(select).toHaveValue('governance.release_execution.approve');
      await expect(requirement.locator('.ts-dropdown [data-selectable]')).toHaveCount(0);
      await expect(requirement.locator('.ts-dropdown input')).toHaveCount(0);
      await expect(requirement.locator('[data-searchable-empty]')).toBeVisible();
      await query.press('Escape');
      await expect(requirement.locator('.ts-dropdown')).toBeHidden();
      await expect(query).toHaveValue('');
      expect(await select.locator('option').count()).toBe(choices);
      await expect(select).toHaveValue('governance.release_execution.approve');
      await picker.click();
      await query.fill('');
      expect(await select.locator('option').count()).toBe(choices);
      await query.press('Escape');
      await page.locator('[data-form-sections-nav] a').first().click();
      const textarea = page.locator('textarea[name=description]');
      await textarea.fill('First');
      await textarea.press('End');
      await textarea.press('Enter');
      await textarea.pressSequentially('Second');
      await expect(textarea).toHaveValue('First\nSecond');
      await requirementLink.click();
      await picker.click();
      await query.evaluate(element => element.scrollIntoView({ block: 'center' }));
      await page.screenshot({ path: `artifacts/tests/acceptance/ux-task-${code}-${width}-${test.info().project.name}.png` });
      const size = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
      expect(size[0]).toBeLessThanOrEqual(size[1] + 1);
      await page.goto('/manage/tasks/');
      const search = page.locator('main input[name=q]');
      await search.fill('ux-keyboard-check');
      await Promise.all([
        page.waitForURL(url => url.searchParams.get('q') === 'ux-keyboard-check', {waitUntil:'domcontentloaded'}),
        search.press('Enter'),
      ]);
      expect(errors).toEqual([]);
    });
  }
}

test('required searchable selection opens on validation and submits the chosen value', async ({ page }) => {
  await login(page, 'ana.admin');
  await page.goto('/manage/settings/assignments/create/');
  const select = page.locator('#id_user');
  const picker = page.locator('#id_user_picker');
  const popup = page.locator('#id_user_popup');
  await expect(picker).toBeVisible();
  await expect(popup).toBeHidden();
  expect(await select.evaluate(element => element.reportValidity())).toBe(false);
  await expect(popup).toBeVisible();
  const query = picker.locator('input[role=combobox]');
  await expect(query).toBeFocused();
  await query.fill('bruno');
  await query.press('Enter');
  await expect(popup).toBeHidden();
  await expect(query).toBeFocused();
  const chosen = await select.inputValue();
  expect(chosen).not.toBe('');
  expect(await select.evaluate(element => new FormData(element.form).get(element.name))).toBe(chosen);
  expect(await select.evaluate(element => element.reportValidity())).toBe(true);
  await select.evaluate(element => element.form.reset());
  await expect(select).toHaveValue('');
  expect(await select.evaluate(element => element.reportValidity())).toBe(false);
  await expect(popup).toBeVisible();
});

test('monitoring keeps strategic context through its filter and back link', async ({ page }) => {
  await login(page, 'bruno.governanca');
  await language(page, 'en');
  await page.goto('/manage/management/strategy/');
  // The consolidated plan is the one with approved monitoring periods; other cycles may be listed first.
  await page.locator('main').getByRole('link', { name: 'IT Plans 2026–2027', exact: true }).click();
  await page.getByRole('navigation', { name: 'Planning phases' }).locator('a[href*="tab=execution"]').click();
  const period = page.locator('main a[href*="/planning/monitoring/"]').first();
  await period.click();
  await expect(page).toHaveURL(/plan=/);
  await expect(page.getByRole('heading', { name: 'Closure and deliberation' })).toBeVisible();
  await expect(page.getByText('The authorized monitoring team submits the period', { exact: false })).toBeVisible();
  // Pending selections apply together and preserve the planning context.
  const unfiltered = page.url();
  await page.locator('input[name=mine]').click();
  expect(page.url()).toBe(unfiltered);
  await submitAndWait(page, page.getByRole('button', { name: 'Apply filters', exact: true }));
  const original = new URL(unfiltered).searchParams;
  await expect(page).toHaveURL(url => url.searchParams.get('mine') === '1'
    && url.searchParams.get('plan') === original.get('plan')
    && url.searchParams.get('revision') === original.get('revision'));
  await expect(page.locator('input[name=mine]')).toBeChecked();
  await page.getByRole('link', { name: 'Back to plan', exact: true }).click();
  await expect(page).toHaveURL(/\/management\/strategy\/plans\/.*tab=execution/);
});

test('catalog and notification guidance remains readable on desktop and mobile', async ({ page }) => {
  await login(page, 'bruno.governanca');
  await language(page, 'en');
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 1000 });
    await page.goto('/manage/portfolio/acquisition-catalogs/new/');
    await expect(page.getByText('Name the organization or system that supplies this catalog.', { exact: true })).toBeVisible();
    await expect(page.getByText('Choose whether the catalog classifies goods, services, or both.', { exact: true })).toBeVisible();
    await page.screenshot({ path: `artifacts/tests/acceptance/ux-catalog-${width}.png`, fullPage: true });
    await page.goto('/manage/notifications/');
    await expect(page.getByRole('button', { name: 'Mark all as read', exact: true })).toBeVisible();
    const size = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    expect(size[0]).toBeLessThanOrEqual(size[1] + 1);
    await page.screenshot({ path: `artifacts/tests/acceptance/ux-notifications-${width}.png`, fullPage: true });
  }
});
