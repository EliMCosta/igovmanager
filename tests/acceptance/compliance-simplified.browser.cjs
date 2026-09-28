const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: "pt-BR", baseURL: setup.baseURL, viewport: { width: 1440, height: 1080 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    async function useSession(value) {
      await context.addCookies([{ name: 'sessionid', value, url: setup.baseURL }]);
    }
    await useSession(setup.ownerSession);
    await page.goto(setup.executeURL);
    await page.locator('[name="result"]').selectOption(setup.partial);
    await page.locator('[name="actual_maturity"][value="2"]').check();
    await page.locator('[name="justification"]').fill('Permissões indevidas na amostra.');
    await page.locator('[name="tests-0-result"]').selectOption('FAIL');
    await page.locator('[name="tests-0-notes"]').fill('Duas contas precisam de revisão.');
    await page.locator('[name="risks"]').selectOption(setup.risk);
    await page.getByText('Adicionar evidência', { exact: true }).click();
    await page.locator('[name="evidence-title"]').fill('Amostra inicial');
    await page.locator('[name="evidence-file"]').setInputFiles({ name: 'amostra.txt', mimeType: 'text/plain', buffer: Buffer.from('Amostra inicial') });
    await page.screenshot({ path: '/screenshots/avaliacao-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
    await page.screenshot({ path: '/screenshots/avaliacao-mobile.png', fullPage: true });
    await page.getByRole('button', { name: 'Salvar e submeter', exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === setup.detailURL);
    await expect(page.getByRole('link', { name: 'Executar avaliação', exact: true })).toHaveCount(0);
    await page.setViewportSize({ width: 1440, height: 1080 });
    await useSession(setup.reviewerSession);
    await page.reload();
    await page.getByText('Encaminhar correção nesta revisão', { exact: true }).click();
    await page.locator('[name="severity"]').selectOption('HIGH');
    await page.locator('[name="remediation_due_date"]').fill(setup.dueDate);
    await page.locator('[name="create_action"]').check();
    await page.locator('[name="action_title"]').fill('Revisar acessos');
    await page.locator('[name="action_description"]').fill('Remover permissões indevidas.');
    await page.locator('[name="action_due_date"]').fill(setup.dueDate);
    await page.getByRole('button', { name: 'Aprovar', exact: true }).click();
    await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
    const findingURL = page.url();
    await useSession(setup.ownerSession);
    await page.reload();
    const completion = page.locator('form[action*="/move/COMPLETED/"]');
    await completion.locator('[name="title"]').fill('Comprovação da correção');
    await completion.locator('[name="file"]').setInputFiles({ name: 'correcao.txt', mimeType: 'text/plain', buffer: Buffer.from('Permissões corrigidas') });
    await completion.locator('[name="completion_notes"]').fill('Contas revisadas e corrigidas.');
    await completion.getByRole('button', { name: 'Concluir providência', exact: true }).click();
    await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);
    await expect(page.getByText('Contas revisadas e corrigidas.', { exact: false })).toBeVisible();
    await page.screenshot({ path: '/screenshots/correcao.png', fullPage: true });
    await page.getByRole('link', { name: 'Reavaliar este controle', exact: true }).click();
    await expect(page.locator('[data-control-picker]')).toContainText(setup.controlCode);
    await page.locator('[name="due_date"]').fill(setup.dueDate);
    await page.getByRole('button', { name: 'Criar campanha', exact: true }).click();
    await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
    await page.getByRole('link', { name: 'Exportar resultados', exact: true }).click();
    await expect(page.locator('[name="campaign"] option:checked')).toContainText('Reavaliação');
    await page.locator('[name="format"]').selectOption('BOTH');
    await page.getByRole('button', { name: 'Salvar', exact: true }).click();
    await expect(page.locator('#report-results tbody tr')).toHaveCount(2);
    const poll = await page.waitForResponse(response => response.url().includes('/compliance/reports/') && response.request().headers()['hx-request'] === 'true');
    expect(poll.status()).toBe(200);
    await page.screenshot({ path: '/screenshots/exportacoes.png', fullPage: true });
    await useSession(setup.auditorSession);
    await page.goto(findingURL);
    await expect(page.getByRole('link', { name: 'Reavaliar este controle', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Concluir providência', exact: true })).toHaveCount(0);
    expect(errors).toEqual([]);
    console.log('Chromium: avaliação, revisão, correção, reavaliação, exportação e consulta do auditor verificadas; desktop e mobile.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
