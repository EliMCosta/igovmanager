const { test, expect } = require("@playwright/test");
const { login, resetSession, apiList, csrfToken } = require("./helpers");

test("risk acceptance requires rationale and validity and records the assessment", async ({ page }) => {
  const suffix = Date.now().toString(36);
  await login(page, "operator.local");
  await page.goto("/manage/management/risks/create/");
  await page.locator('[name="code"]').fill(`R-${suffix}`);
  await page.locator('[name="title"]').fill(`Risco ${suffix}`);
  await page.locator('[name="description"]').fill("Risco acompanhado pela gestão.");
  await page.locator('[name="category"]').selectOption({ label: "ICT service continuity" });
  await page.locator('#id_unit').selectOption({ label: "TIC — Information and Communication Technology" });
  await page.locator('[name="owner"]').selectOption({ label: "operator.local" });
  for (const field of ["probability", "impact", "residual_probability", "residual_impact"]) {
    await page.locator(`[name="${field}"]`).fill("2");
  }
  await page.locator('[name="response"]').selectOption("ACCEPT");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator(".error-summary")).toContainText("validade");
  await expect(page.locator('[name="title"]')).toHaveValue(`Risco ${suffix}`);
  await page.locator('[name="rationale"]').fill("Aceitação temporária dentro da tolerância aprovada.");
  const future = new Date();
  future.setUTCDate(future.getUTCDate() + 30);
  await page.locator('[name="accepted_until"]').fill(future.toISOString().slice(0, 10));
  await page.locator('[name="next_review"]').fill(future.toISOString().slice(0, 10));
  await page.locator('[name="treatment_plan"]').fill("Reavaliar a exposição no próximo ciclo.");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(`Risco ${suffix}`);
  await expect(page.locator("main")).toContainText("Aceitação temporária dentro da tolerância aprovada.");
});

test("topology accepts dependencies and supports correction of cyclic relationships", async ({ page }) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const names = [`Origem ${suffix}`, `Destino ${suffix}`];
  for (const name of names) {
    await page.goto("/manage/portfolio/services/create/");
    await page.getByLabel(/^Nome/).fill(name);
    await page.getByLabel("Tipo de serviço").selectOption("TECHNICAL");
    await page.getByLabel(/^Descrição/).fill("Dependência revisada no navegador.");
    await page.locator('#id_unit').selectOption({ label: "TIC — Information and Communication Technology" });
    await page.getByRole("button", { name: "Salvar", exact: true }).click();
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(name);
  }
  async function relation(source, target) {
    await page.goto("/manage/management/topology/relationships/create/");
    await page.locator('[name="source"]').selectOption({ label: source });
    await page.locator('[name="target"]').selectOption({ label: target });
    await page.locator('[name="relation"]').selectOption("DEPENDS_ON");
    await page.getByRole("button", { name: "Salvar", exact: true }).click();
  }
  await relation(names[0], names[1]);
  await expect(page).not.toHaveURL(/relationships\/create/);
  await relation(names[1], names[0]);
  await expect(page.locator(".error-summary")).toContainText("ciclo");
  await expect(page.locator('[name="source"] option:checked')).toHaveText(names[1]);
  await page.getByRole("link", { name: "Cancelar", exact: true }).click();
  await expect(page).not.toHaveURL(/relationships\/create/);
});

test("imports reject invalid files, import CSV, and export through the worker", async ({ page }) => {
  test.setTimeout(120000);
  page.on("dialog", dialog => dialog.accept());
  const suffix = Date.now().toString(36);
  await login(page, "elena.contratos");
  await page.goto("/manage/operation/imports/create/");
  await page.getByLabel("Arquivo CSV").setInputFiles({ name: "invalid.xlsx", mimeType: "application/octet-stream", buffer: Buffer.from("invalid") });
  await page.getByRole("button", { name: "Enviar para validação" }).click();
  await expect(page.locator(".error-summary")).toContainText("CSV");
  const csv = [
    "number;year;supplier_name;tax_id;tax_country;object;unit;start_date;end_date;value",
    `REV-${suffix};2026;Fornecedor de revisão;11222333000181;BR;Entrega ${suffix};TIC;2026-01-01;2027-12-31;1000`,
  ].join("\n");
  await page.getByLabel("Arquivo CSV").setInputFiles({ name: `review-${suffix}.csv`, mimeType: "text/csv", buffer: Buffer.from(csv) });
  await page.getByRole("button", { name: "Enviar para validação" }).click();
  await expect(page.getByRole("button", { name: "Confirmar importação" })).toBeVisible({ timeout: 60000 });
  await expect(page.getByRole("heading", { name: "Linhas do lote" })).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: `REV-${suffix}` })).toBeVisible();
  await page.getByRole("button", { name: "Confirmar importação" }).click();
  await expect.poll(async () => {
    await page.reload();
    return page.locator("#import-status-summary .content-heading").innerText();
  }, { timeout: 60000 }).toContain("Concluída");
  await page.goto("/manage/portfolio/contracts/");
  await page.getByRole("button", { name: "Exportar contratos", exact: true }).click();
  await page.getByRole("button", { name: "CSV completo", exact: true }).click();
  await expect(page.getByRole("link", { name: "Baixar arquivo" })).toBeVisible({ timeout: 60000 });
  const response = await page.request.get(await page.getByRole("link", { name: "Baixar arquivo" }).getAttribute("href"));
  expect(response.status()).toBe(200);
  expect(await response.text()).toContain(`Entrega ${suffix}`);
});

test("three personas correct, return, and approve compliance assessments", async ({ page }) => {
  page.on("dialog", dialog => dialog.accept());
  await login(page, "bruno.governanca");
  const seeds = await apiList(page, "/api/v1/management/compliance/assessments/");
  const seed = seeds.find(item => item.risks.length > 0);
  expect(seed).toBeTruthy();
  const campaigns = await apiList(page, "/api/v1/management/compliance/campaigns/");
  const source = campaigns.find(item => item.id === seed.campaign);
  const today = new Date().toISOString().slice(0, 10);
  const due = new Date(Date.now() + 30 * 86400000).toISOString().slice(0, 10);
  const created = await page.request.post("/api/v1/management/compliance/campaigns/", {
    headers: { "X-CSRFToken": await csrfToken(page) },
    data: { program: source.program, name: `[PW] Revisão ${Date.now()}`, starts_on: today,
      due_date: due, controls: [seed.program_control], reviewer: seed.reviewer },
  });
  expect(created.status(), await created.text()).toBe(201);
  const campaign = await created.json();
  const assessment = (await apiList(page, "/api/v1/management/compliance/assessments/")).find(item => item.campaign === campaign.id);
  expect(assessment).toBeTruthy();
  await resetSession(page);
  await login(page, "diego.arquiteto");
  const url = `/manage/management/compliance/assessments/${assessment.id}/`;

  async function execute(notes) {
    await page.getByRole("link", { name: "Executar avaliação", exact: true }).click();
    await page.locator('#id_result').selectOption("NAO_CONFORME");
    await page.locator('#id_actual_maturity').fill("1");
    await page.locator('#id_justification').fill(notes);
    for (const field of await page.locator('select[name$="-result"]').all()) {
      await field.selectOption("FAIL");
    }
    for (const field of await page.locator('textarea[name$="-notes"]').all()) {
      await field.fill("A amostra confirma a necessidade de uma ação corretiva.");
    }
    const risk = await page.locator('[name="risks"] option').first().getAttribute("value");
    expect(risk).toBeTruthy();
    await page.locator('[name="risks"]').selectOption(risk);
    await page.getByRole("button", { name: "Salvar e submeter", exact: true }).click();
    await expect(page.locator(".content-heading")).toContainText("Apresentado");
    await expect(page.getByRole("button", { name: "Aprovar", exact: true })).toHaveCount(0);
  }
  await page.goto(url);
  await execute("A amostra apresenta falhas documentadas pela primeira linha.");
  await resetSession(page);
  await login(page, "carla.conformidade");
  await page.goto(url);
  const returnForm = page.locator('form[action$="/return/"]');
  await returnForm.locator('[name="notes"]').fill("Esclarecer a extensão da amostra analisada.");
  await returnForm.getByRole("button", { name: "Devolver", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Devolvida");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await page.goto(url);
  await execute("A amostra contém dez registros; dois apresentam falhas de execução.");
  await resetSession(page);
  await login(page, "carla.conformidade");
  await page.goto(url);
  const approveForm = page.locator('form[action$="/approve/"]');
  await approveForm.locator('[name="notes"]').fill("Conclusão confirmada pela segunda linha.");
  await approveForm.getByRole("button", { name: "Aprovar", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Aprovada");
  await expect(page.getByRole("heading", { name: "Achado de conformidade", exact: true })).toBeVisible();
});
