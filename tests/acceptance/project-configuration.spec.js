const fs = require('node:fs');
const { test, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

for (const width of [1440, 768, 390]) {
  test(`project configuration and owners — ${width}px`, async ({ browser }, testInfo) => {
    test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, 'Requires an isolated database and project-workspace.seed.py');
    const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, 'utf8'));
    const baseURL = process.env.ACCEPTANCE_BASE_URL;
    const context = await browser.newContext({ baseURL, viewport: { width, height: 1000 }, locale: 'pt-BR', reducedMotion: 'reduce' });
    await context.addCookies([{ name: 'sessionid', value: fixture.session, url: baseURL }]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const base = `/manage/portfolio/projects/${fixture.project}`;
    try {
      await page.goto(`${base}/edit/`);
      await expect(page.locator('h2').filter({ hasText: /^Configurações do projeto$/ })).toBeVisible();
      const item = id => page.locator(`[data-catalog-item="${id}"]`);
      const link = id => item(id).locator('input[data-item-only]');
      await expect(item(fixture.product).locator('summary')).toContainText(fixture.owner_name);
      await expect(link(fixture.product)).toBeChecked();
      await page.locator('select[name=approach]').selectOption('SCRUM');
      await page.locator('input[name=scrum_enabled]').check();
      await item(fixture.service).evaluate(element => { element.open = true; });
      await link(fixture.service).check();
      await page.getByRole('button', { name: 'Salvar configurações', exact: true }).focus();
      await page.keyboard.press('Enter');
      await expect(link(fixture.service)).toBeChecked();
      await expect(page.getByRole('alert').filter({ hasText: 'Projeto atualizado.' })).toBeVisible();
      const labels = await page.locator('[data-project-tabs] a').allTextContents();
      expect(labels.map(label => label.trim())).toEqual([
        'Visão geral', 'Escopo e tarefas', 'Backlog de Produto', 'Sprints', 'OKRs',
        'Equipe', 'Gestão', 'Configurações', 'Histórico',
      ]);
      await page.screenshot({ path: testInfo.outputPath('settings.png'), fullPage: true });
      if (width === 768) {
        await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBeTruthy();
        await page.screenshot({ path: testInfo.outputPath('settings-enlarged.png'), fullPage: true });
        await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBeTruthy();
      const accessibility = await new AxeBuilder({ page }).include('.form-panel').include('[data-project-tabs]').analyze();
      expect(accessibility.violations).toEqual([]);
      await item(fixture.pending_service).evaluate(element => { element.open = true; });
      await link(fixture.pending_service).check();
      await page.getByRole('button', { name: 'Salvar configurações', exact: true }).click();
      await expect(page.getByText(/precisa de um responsável ativo no portfólio/)).toBeVisible();
      await expect(link(fixture.service)).toBeChecked();
      await expect(link(fixture.pending_service)).toBeChecked();
      await page.screenshot({ path: testInfo.outputPath('validation.png'), fullPage: true });
      await item(fixture.service).evaluate(element => { element.open = true; });
      await link(fixture.service).check();
      await link(fixture.pending_service).uncheck();
      await page.locator('input[name=okr_enabled]').uncheck();
      await page.getByRole('button', { name: 'Salvar configurações', exact: true }).click();
      await expect(page.getByText('Encerre o ciclo de OKRs ativo antes de desabilitar o recurso.', { exact: true })).toBeVisible();
      await page.locator('input[name=okr_enabled]').check();
      await page.getByRole('button', { name: 'Salvar configurações', exact: true }).click();
      await expect(page.getByRole('alert').filter({ hasText: 'Projeto atualizado.' })).toBeVisible();
      await page.goto(`${base}/views/team/`);
      await expect(page.locator('table').last().locator('tr').filter({ hasText: fixture.owner_name })).toHaveCount(1);
      await page.screenshot({ path: testInfo.outputPath('team.png'), fullPage: true });
      expect(errors).toEqual([]);
      const ownerContext = await browser.newContext({ baseURL, viewport: { width, height: 1000 }, locale: 'pt-BR', reducedMotion: 'reduce' });
      try {
        await ownerContext.addCookies([{ name: 'sessionid', value: fixture.owner_session, url: baseURL }]);
        const ownerPage = await ownerContext.newPage();
        await ownerPage.goto(`${base}/`);
        await expect(ownerPage.locator('[data-project-tabs]')).toBeVisible();
        await expect(ownerPage.locator(`[data-project-tabs] a[href="${base}/edit/"]`)).toHaveCount(0);
        const response = await ownerPage.goto(`${base}/edit/`);
        expect(response.status()).toBe(403);
      } finally {
        await ownerContext.close();
      }
    } finally {
      await context.close();
    }
  });
}
