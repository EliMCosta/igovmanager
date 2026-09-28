const { chromium, expect } = require('@playwright/test');
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'pt-BR' });
  await context.tracing.start({ screenshots: true, snapshots: true });
  const page = await context.newPage();
  page.on('dialog', dialog => dialog.accept());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  async function identity(name) {
    await context.clearCookies();
    await context.addCookies([{ name: 'sessionid', value: data[name + 'Session'], url: data.base }]);
  }
  async function go(path) {
    const response = await page.goto(new URL(path, data.base).href);
    expect(response.status()).toBe(200);
  }
  async function fields(values, form = page.locator('.form-panel form')) {
    for (const [name, value] of Object.entries(values)) {
      const field = form.locator(`[name="${name}"]`);
      const tag = await field.evaluate(el => el.tagName);
      if (tag === 'SELECT') await field.selectOption(String(value));
      else await field.fill(String(value));
    }
  }
  async function save(values) {
    await fields(values);
    await page.locator('.form-actions-sticky button[type="submit"]').click();
    await expect(page.locator('.error-summary')).toHaveCount(0);
  }
  try {
    await identity('manager');
    await go(data.workspace);
    await page.getByRole('link', { name: 'Criar linha de base do ciclo', exact: true }).click();
    await save({ program: data.program, release: data.release, action: data.action,
      scope: 'Digital services', expected_result: 'Controles eficazes',
      verification_method: 'Avaliação interna com evidências', resources: 'Equipe e orçamento da ação' });
    await expect(page.getByRole('heading', { name: 'Copiar controles do catálogo SCF' })).toBeVisible();
    await page.locator('[name="q"]').fill(data.controlCode);
    await page.getByRole('button', { name: 'Filtrar', exact: true }).click();
    await page.locator(`[name="controls"][value="${data.control}"]`).check();
    await page.locator('[name="rationale"]').fill('Controle selecionado para o ciclo');
    await page.getByRole('button', { name: 'Copiar controles selecionados', exact: true }).click();
    await page.getByRole('link', { name: 'Configurar controles, responsáveis e avaliações' }).click();
    const baselineUrl = page.url();
    const defaults = page.locator('form').filter({ has: page.getByRole('button', { name: 'Aplicar a todos', exact: true }) });
    await fields({ owner: data.manager, target_maturity: '3', execution_mode: 'LOCAL', cadence: 'ANNUAL' }, defaults);
    await defaults.getByRole('button', { name: 'Aplicar a todos', exact: true }).click();
    await page.getByRole('button', { name: 'Confirmar e aplicar', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Ativar revisão', exact: true })).toBeDisabled();
    await go(data.approval);
    await page.locator('#recorder-plan').selectOption(data.approver);
    await page.getByRole('button', { name: 'Submeter minuta', exact: true }).click();
    await identity('approver');
    await go(data.approval);
    for (const reference of ['ATA-PDCA-APPRAISAL', 'ATA-PDCA-APPROVAL']) {
      await go(data.approval);
    await page.getByRole('link', { name: 'Registrar deliberação', exact: true }).click();
    await save({ outcome: 'APPROVED', reference, decided_on: data.today,
      opinion: 'Planejamento de controles aprovado', evidence_url: 'https://atas.example.invalid/pdca-browser' });
    }
    await identity('manager');
    await go(baselineUrl);
    await page.getByRole('button', { name: 'Ativar revisão', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Ativar revisão', exact: true })).toHaveCount(0);
    await go(data.workspace);
    await page.getByRole('link', { name: 'Analisar resultados e decidir', exact: true }).click();
    await fields({ action: data.action, analysis: 'A configuração precisa de ajuste', disposition: 'CORRECT', rationale: 'Corrigir e verificar a eficácia' });
    await page.locator('[name="has_deviation"]').check();
    await page.locator('.form-actions-sticky button[type="submit"]').click();
    await page.getByRole('link', { name: 'Definir correção ou melhoria', exact: true }).click();
    await save({ description: 'Ajustar a configuração e repetir o teste', owner: data.manager, due_date: data.due });
    await expect(page.getByText('Ajustar a configuração e repetir o teste', { exact: true })).toBeVisible();
    await page.screenshot({ path: '/artifacts/pdca-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.getByRole('heading', { name: 'Agir e melhorar', exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBeTruthy();
    await page.screenshot({ path: '/artifacts/pdca-mobile.png', fullPage: true });
    expect(errors).toEqual([]);
  } finally {
    await context.tracing.stop({ path: '/artifacts/pdca-trace.zip' });
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
